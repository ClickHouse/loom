"""A file's compiler-tier rows are as current as the last run of the tier that owns it
(`compiler_tiers.path_tier`): a TypeScript, Go or Python file is never read fresh
or stale against the C++ tier's run, and a Go file whose module that run did not build
is not read fresh either."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import hashlib
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.api.models_ingest import CodeScipIngestInput, CodeScipIngestOutput
from server.code.app import ingest
from server.code.app.index import compiler_tier, entry_lock, gitrepo, scip_delta
from server.code.app.index.compiler_tier import TierDegraded
from server.code.app.index.output_mask import Unmasked
from server.code.app.index.scip_delta import (
    ScipDelta,
    ScipEdge,
    ScipFile,
    ScipSymbol,
    apply_delta,
)
from server.code.domain.index import compiler_tiers
from server.code.domain.index.blame_range import sha_text
from server.code.domain.index.compiler_tiers import (
    moved_bases_of,
    moved_detail,
    moved_detail_of,
    owns_path,
)
from server.code.store.index import CodeRepo, scip_staging
from server.code.store.index import base as store_base
from server.code.store.index import rows as rows_module
from server.code.store.index.rows import build_row
from server.code.store.index.symbols import UNMOVED_APPLY, LastRow
from server.code.workers import scip_apply
from server.code.workers import scip_go_delta as go_worker
from server.core.ch import get_client, sequential_reads_active
from server.core.errors import BackendTimeoutError, BackendUnavailableError
from server.core.versions import next_version
from server.settings import settings
from tests.integration._resources import own_scip_batches, unique_org
from tests.unit.code_fixtures import repo_config

TS, GO, STUB, PY, CPP = "web/app.ts", "cmd/main.go", "lib/api.pyi", "lib/run.py", "src/core.cpp"
JAVA, SCALA = "core/src/main/java/App.java", "core/src/main/scala/Main.scala"


def _go_file(path: str) -> ScipFile:
    return ScipFile(path=path, symbols=[ScipSymbol(qualified_name=path, line_start=1, line_end=2)])


def _ago(minutes: int) -> datetime:
    """Naive UTC, as the store's clock (`_now`) hands it out."""
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=minutes)


def _fast_tier_writes(
    ch_client: Any,
    org: str,
    ns: str,
    paths: list[str],
    at: datetime,
    commit: str = "",
    blobs: dict[str, str] | None = None,
) -> None:
    """The fast tier's row of each file, indexed at `commit`, holding the blob `blobs`
    names for it, and written when its bytes changed at `at`. The raw client reads a
    naive datetime as the host's local time, so it gets `at` marked UTC."""
    blobs = blobs or {}
    ch_client.insert(
        "loom.code_files",
        [[org, ns, p, at.replace(tzinfo=UTC), commit, blobs.get(p, "")] for p in paths],
        column_names=["org", "namespace", "path", "created_at", "indexed_commit", "blob_sha"],
    )


async def _tiers_ran(
    repo: CodeRepo,
    org: str,
    ns: str,
    at: datetime,
    keys: list[str],
    monkeypatch: pytest.MonkeyPatch,
    *,
    commit: str = "a" * 40,
) -> None:
    """Each tier of `keys` writes its watermark at `at`, stamped and versioned then, as a
    pass that ran then left it (`restamp_current` writes past a settled row only);
    `commit=''` is a full-run reset."""
    version = int(at.replace(tzinfo=UTC).timestamp()) * 1_000_000_000
    with monkeypatch.context() as clock:
        clock.setattr(store_base, "_now", lambda: at)
        for key in keys:
            await repo.set_state(org, ns, key, commit, past=version - 1)


def _ahead_of_the_clock(ch_client: Any, org: str, ns: str, key: str) -> None:
    """The `key` row again at a version an hour past ClickHouse's clock, as a write on a
    replica whose clock runs ahead leaves it: the key's next write at its next version
    takes the floor, one past the row (`next_version`)."""
    where = (
        " FROM loom.code_index_state FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND state_key = {key:String}"
    )
    params = {"org": org, "ns": ns, "key": key}
    ch_client.command(
        "INSERT INTO loom.code_index_state (org, namespace, state_key, state_value, detail,"
        " updated_at, version) SELECT org, namespace, state_key, state_value, detail,"
        " updated_at, toUInt64(toUnixTimestamp64Nano(now64(9))) + 3600000000000" + where,
        parameters=params,
    )
    ahead = ch_client.query(
        "SELECT version > toUInt64(toUnixTimestamp64Nano(now64(9))) + 3000000000000" + where,
        parameters=params,
    ).result_rows
    assert ahead == [(1,)], ahead


async def _repo() -> CodeRepo:
    await get_client().connect()
    return CodeRepo()


@pytest.mark.asyncio
async def test_each_file_reads_against_the_watermark_of_the_tier_that_owns_it(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("scip-tier-watermark"), "code-tier-watermark"
    paths = [TS, GO, STUB, JAVA, CPP]
    repo = await _repo()

    _fast_tier_writes(ch_client, org, ns, paths, _ago(180))
    await _tiers_ran(
        repo,
        org,
        ns,
        _ago(120),
        ["scip_commit_ts", "scip_commit_go", "scip_commit_py", "scip_commit_jvm"],
        monkeypatch,
    )
    # no C++ run in the namespace: only the C++ file has no watermark to be current against
    assert await repo.scip_stale_paths(org, ns, paths) == {CPP}

    _fast_tier_writes(ch_client, org, ns, paths, _ago(60))
    assert await repo.scip_stale_paths(org, ns, paths) == set(paths)

    await _tiers_ran(
        repo,
        org,
        ns,
        _ago(15),
        ["scip_commit_ts", "scip_commit_go", "scip_commit_jvm"],
        monkeypatch,
    )
    assert await repo.scip_stale_paths(org, ns, paths) == {STUB, CPP}

    # a reset for a full run clears the watermark: the tier's rows are not current again
    # until that run lands
    await _tiers_ran(
        repo, org, ns, _ago(10), ["scip_commit_go", "scip_commit_jvm"], monkeypatch, commit=""
    )
    assert await repo.scip_stale_paths(org, ns, paths) == {GO, STUB, JAVA, CPP}


@pytest.mark.asyncio
async def test_a_cpp_run_vouches_for_no_other_tiers_file(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("scip-tier-watermark"), "code-tier-watermark"
    paths = [TS, GO, STUB, PY, JAVA, SCALA, CPP]
    repo = await _repo()

    _fast_tier_writes(ch_client, org, ns, paths, _ago(60))
    await _tiers_ran(repo, org, ns, _ago(30), ["scip_commit"], monkeypatch)
    # a Python, Java or Scala file reads stale too while its tier has not run
    assert await repo.scip_stale_paths(org, ns, paths) == {TS, GO, STUB, PY, JAVA, SCALA}


GO_A, GO_B = "a/x.go", "b/y.go"
# The branch's Go changes, by window: `2` changes a file in each module, `3` reverts `a`'s
C1, C2, C3 = "1" * 40, "2" * 40, "3" * 40
_WINDOWS = {(C1, C2): [GO_A, GO_B], (C2, C3): [GO_A], (C1, C3): [GO_B]}


async def _go_partial_run(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, org: str, ns: str
) -> tuple[CodeRepo, Any, dict[str, bool | str]]:
    """A namespace that runs only Go, built at `1`: the branch moves to `2`, changing a
    file in module `a` and one in module `b`, and a pass builds `b` while `a` fails. The
    repository, the entry, and which modules the next harness runs build (`skips`: the
    module builds and its delta skips each document)."""
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B], _ago(180))
    await apply_delta(
        repo, org, ns, ScipDelta(commit=C1, files=[_go_file(GO_A), _go_file(GO_B)]), tier="go"
    )
    await _tiers_ran(repo, org, ns, _ago(120), ["scip_commit_go"], monkeypatch, commit=C1)
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B], _ago(60))
    await repo.set_state(org, ns, "git_head", C2)
    builds: dict[str, bool | str] = {"a": False, "b": True}

    async def harness(co: Path, base: str, head: str, out: Path, modules: list[str], cfg: Any):
        log = ""
        for m in modules:
            files = [_go_file(p).model_dump() for p in _WINDOWS[base, head] if p[0] == m]
            if not files:
                (out / f"{m}.skip").touch()
                log += f"skip {m} (no Go change in window)\n"
            elif not builds[m]:
                log += f"skip {m}: scip-go failed: x\n"
            else:
                delta: dict[str, Any] = {"delta_version": 1, "commit": head, "files": files}
                if builds[m] == "skips":
                    delta.update(
                        delta_version=2, files=[], skipped_files=[f["path"] for f in files]
                    )
                (out / f"{m}.json").write_text(json.dumps(delta))
                log += f"done {m}\n"
        return Unmasked(log.encode())

    async def changed(co: Path, base: str, head: str) -> list[str]:
        return _WINDOWS[base, head]

    monkeypatch.setattr(go_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(go_worker, "git", AsyncMock())
    monkeypatch.setattr(go_worker, "_run_harness", harness)
    monkeypatch.setattr(go_worker, "_module_dirs", AsyncMock(return_value=["a", "b"]))
    monkeypatch.setattr(go_worker, "_changed_paths", changed)
    cfg = repo_config(org=org, namespace=ns, scip_producer="go")
    with pytest.raises(TierDegraded):
        await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())
    # the watermark moved past both changes, and only `b`'s was applied
    assert await repo.get_state(org, ns, "scip_commit_go") == C2
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == {GO_A}
    return repo, cfg, builds


@pytest.mark.asyncio
async def test_a_go_module_a_pass_did_not_build_reads_stale_until_its_delta_applies(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    org, ns = unique_org("scip-go-partial"), "code-go-partial"
    repo, cfg, builds = await _go_partial_run(ch_client, monkeypatch, tmp_path, org, ns)
    builds["a"] = True  # the next pass runs `a` again from the base it failed at
    assert await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == set()
    assert await repo.scip_stale_marks(org, ns, "go") == set()


@pytest.mark.asyncio
async def test_a_reverted_change_to_a_go_module_that_did_not_build_reads_fresh_again(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The branch reverts the change `a` failed on: `a`'s run from the base it failed at
    finds no Go change, so no delta names `a/x.go`, whose content is again what its rows
    describe. The run ends the file's mark."""
    org, ns = unique_org("scip-go-revert"), "code-go-revert"
    repo, cfg, _ = await _go_partial_run(ch_client, monkeypatch, tmp_path, org, ns)
    await repo.set_state(org, ns, "git_head", C3)
    _fast_tier_writes(ch_client, org, ns, [GO_A], _ago(30))  # the revert rewrites the file
    assert await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())
    assert await repo.get_state(org, ns, "scip_commit_go") == C3
    assert await repo.get_state(org, ns, "scip_commit_go_retry") == ""
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == set()
    assert await repo.scip_stale_marks(org, ns, "go") == set()


@pytest.mark.asyncio
async def test_a_retry_with_nothing_to_build_whose_move_fails_keeps_its_marks_and_its_retry(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`3` reverts the change `a` failed on, and `a`'s run from `1` finds no Go change. Its
    move then fails: the watermark stays at `2`, and `a/x.go`'s unbuilt mark and the retry
    key, which only a move that lands ends and clears, stand. `4` puts `2`'s change back,
    so the window from `2` holds no Go change: the next pass runs `a` again from `1`, which
    fails as it did at `2`, while the watermark moves to `4` with the file stale. `5`
    reverts the change once more: `a`'s run from `1` finds nothing to build, its move
    lands, and the file reads current, its retry cleared."""
    from server.code.app.index.entry_lock import tier_rows

    org, ns = unique_org("scip-go-unmoved-end"), "code-go-unmoved-end"
    repo, cfg, _ = await _go_partial_run(ch_client, monkeypatch, tmp_path, org, ns)
    c4, c5 = "4" * 40, "5" * 40
    windows = {(C2, c4): [], (C1, c4): [GO_A, GO_B], (c4, c5): [GO_A], (C1, c5): [GO_B]}
    for window, changed in windows.items():
        monkeypatch.setitem(_WINDOWS, window, changed)
    key = go_worker.WATERMARK
    owed = json.dumps({"a": C1})

    async def native_pass(head: str) -> bool:
        await repo.set_state(org, ns, "git_head", head)
        async with tier_rows(key, org, ns):  # as `run_tier` runs each entry
            return await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())

    _fast_tier_writes(ch_client, org, ns, [GO_A], _ago(30))  # the revert rewrites the file
    with monkeypatch.context() as patch:
        patch.setattr(go_worker, "_move_watermark", AsyncMock(side_effect=TimeoutError("move")))
        with pytest.raises(TimeoutError):
            await native_pass(C3)
    assert await repo.get_state(org, ns, key) == C2
    assert await repo.get_state(org, ns, f"{key}_retry") == owed
    assert await repo.scip_stale_marks(org, ns, "go", value=f"unbuilt:{C1}") == {GO_A}
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == {GO_A}
    _fast_tier_writes(ch_client, org, ns, [GO_A], _ago(20))  # `4` writes `2`'s bytes again
    with pytest.raises(TierDegraded):
        await native_pass(c4)
    assert await repo.get_state(org, ns, key) == c4
    assert await repo.get_state(org, ns, f"{key}_retry") == owed
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == {GO_A}
    _fast_tier_writes(ch_client, org, ns, [GO_A], _ago(10))  # `5` reverts it again
    assert await native_pass(c5)
    assert await repo.get_state(org, ns, key) == c5
    assert await repo.get_state(org, ns, f"{key}_retry") == ""
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["build", "retire", "move", "end", "retry"])
async def test_a_retried_module_whose_pass_stops_after_its_apply_runs_whole_next(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stop: str
) -> None:
    """`b` changes `svc/go.mod` and `svc` fails, owed a retry from `a`. `c` changes the
    manifest again and `lib/x.go`: `svc` builds whole from `a` and its delta applies
    `svc/old.go` at `c`, then the pass stops: in `lib`'s run from `b` after that apply, at
    the retire of the deletions it owes, at its move, at the end of the module's unbuilt
    marks once the move landed, or at the retry's clear after that. The file's rows hold
    `c`'s build, which a run from `a` does not answer for: `d` puts `a`'s manifest back, so
    `a..d` changes nothing of `svc` while `c..d` does. The next pass runs `svc` whole and
    applies the file at `d`, which then reads current with no mark."""
    from server.code.app.index.entry_lock import tier_rows

    org, ns = unique_org("scip-go-stopped-tail"), "code-go-stopped-tail"
    repo = await _repo()
    a, b, c, d = (n * 40 for n in "abcd")
    mod, old, lib = "svc/go.mod", "svc/old.go", "lib/x.go"
    _fast_tier_writes(ch_client, org, ns, [old, lib], _ago(180))
    files = [_symbol_file(old, "svc.a"), _symbol_file(lib, "lib.a")]
    await apply_delta(repo, org, ns, ScipDelta(commit=a, files=files), tier="go")
    key = go_worker.WATERMARK
    await _tiers_ran(repo, org, ns, _ago(120), [key], monkeypatch, commit=a)
    # each commit changes the manifest, `c` also `lib`'s file, and `d` puts `a`'s back
    windows = {(a, b): [mod], (a, c): [mod, lib], (b, c): [mod, lib]}
    windows |= {(a, d): [lib], (b, d): [mod, lib], (c, d): [mod]}
    builds = {"svc": False, "lib": True}
    runs: list[tuple[str, str, list[str]]] = []

    async def harness(co: Path, base: str, head: str, out: Path, modules: list[str], cfg: Any):
        runs.append((base, head, list(modules)))
        if stop == "build" and head == c and "lib" in modules:
            raise TimeoutError(stop)  # the run after `svc`'s: its harness fails
        log = ""
        for m in modules:
            if base != "--full" and not any(p.startswith(f"{m}/") for p in windows[base, head]):
                (out / f"{m}.skip").touch()
                log += f"skip {m} (no Go change in window)\n"
            elif not builds[m]:
                log += f"skip {m}: scip-go failed: x\n"
            else:  # a full run, or a change: the module's every file
                paths = [p for p in (old, lib) if p.startswith(f"{m}/")]
                files = [_symbol_file(p, f"{m}.{head[0]}").model_dump() for p in paths]
                delta = {"delta_version": 1, "commit": head, "files": files}
                (out / f"{m}.json").write_text(json.dumps(delta))
                log += f"done {m}\n"
        return Unmasked(log.encode())

    async def changed(co: Path, base: str, head: str, *, deleted_only: bool = False) -> list[str]:
        return [] if deleted_only else windows[base, head]

    async def tracked(co: Path, modules: set[str]) -> list[str]:
        return [p for p in (mod, old, lib) if p.split("/")[0] in modules]

    monkeypatch.setattr(go_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(go_worker, "git", AsyncMock())
    monkeypatch.setattr(go_worker, "_run_harness", harness)
    monkeypatch.setattr(go_worker, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(go_worker, "_workspace_dirs", AsyncMock(return_value=[]))
    monkeypatch.setattr(go_worker, "_changed_paths", changed)
    monkeypatch.setattr(go_worker, "_tracked_files", tracked)
    cfg = repo_config(org=org, namespace=ns, scip_producer="go")

    async def native_pass(head: str) -> bool:
        await repo.set_state(org, ns, "git_head", head)
        async with tier_rows(key, org, ns):  # as `run_tier` runs each entry
            return await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())

    with pytest.raises(TierDegraded):
        await native_pass(b)
    assert await repo.get_state(org, ns, go_worker.RETRY) == json.dumps({"svc": a})
    assert await repo.scip_stale_marks(org, ns, "go", value=f"unbuilt:{a}") == {old}
    builds["svc"] = True
    _fast_tier_writes(ch_client, org, ns, [lib], _ago(60))  # `c` changes `lib`'s file
    set_state = repo.set_state

    async def retry_kept(org: str, ns: str, state_key: str, value: str, *args: Any, **kw: Any):
        if state_key == go_worker.RETRY and not value:  # the clear once the move landed
            raise TimeoutError("retry")
        return await set_state(org, ns, state_key, value, *args, **kw)

    stops = {"retire": "_retire_owed", "move": "_move_watermark", "end": "_end_unbuilt"}
    with monkeypatch.context() as patch:
        if stop in stops:
            patch.setattr(go_worker, stops[stop], AsyncMock(side_effect=TimeoutError(stop)))
        elif stop == "retry":
            patch.setattr(repo, "set_state", retry_kept)
        with pytest.raises(TimeoutError):
            await native_pass(c)
    assert await repo.get_state(org, ns, key) == (c if stop in ("end", "retry") else b)
    assert await _names(repo, org, ns, old) == {"svc.c"}
    assert await native_pass(d)
    assert await _names(repo, org, ns, old) == {"svc.d"}
    assert ("--full", d, ["svc"]) in runs
    assert await repo.get_state(org, ns, key) == d
    assert await repo.get_state(org, ns, go_worker.RETRY) == ""
    assert await repo.scip_stale_marks(org, ns, "go") == set()
    assert await repo.scip_stale_paths(org, ns, [old, lib]) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["move", "marks"])
@pytest.mark.parametrize("second", ["skips", "applies", "fails"])
async def test_a_module_an_overlapping_pass_left_owed_in_full_stays_owed_past_a_move(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, first: str, second: str
) -> None:
    """`b` changes `svc/go.mod` and `svc` fails, owed a retry from `a` with the watermark at
    `b`. Two passes then run at once, as where no lease keeps them apart (the ClickHouse
    authority): one retries `svc` at `b`, the other targets `d`, which puts `a`'s `go.mod`
    back (and adds `svc/new.go` where its run of `svc` applies or fails), and reads the key
    while the first builds. The first owes `svc` in full, applies `b`'s build of
    `svc/old.go` at the watermark's own commit, an apply no claim marks, and stops before
    its move, or inside the apply once its rows are written, before it ends the file's
    unbuilt mark from `a`. The second runs `svc` from `a`, which finds nothing to build,
    applies `new.go` alone, or fails, and its claim finds `svc` owed in full: no run of it
    built `svc` in full, so its move leaves `svc` owed so, and `old.go`, whose rows hold
    `b`'s build, marked stale, by its own mark or by the one from `a`, which the move does
    not end. The next pass runs `svc` in full, and the file reads current."""
    from server.code.app.index import scip_delta
    from server.code.app.index.entry_lock import tier_rows

    org, ns = unique_org("scip-go-overlap"), "code-go-overlap"
    repo = await _repo()
    a, b, d = (n * 40 for n in "abd")
    mod, old, new = "svc/go.mod", "svc/old.go", "svc/new.go"
    added = [] if second == "skips" else [new]
    windows = {(a, b): [mod], (a, d): added, (b, d): [mod, *added]}
    files_at = {b: [old], d: [old, *added]}
    _fast_tier_writes(ch_client, org, ns, [old], _ago(180))
    await apply_delta(
        repo, org, ns, ScipDelta(commit=a, files=[_symbol_file(old, "old.a")]), tier="go"
    )
    key = go_worker.WATERMARK
    await _tiers_ran(repo, org, ns, _ago(120), [key], monkeypatch, commit=a)
    failing = {b}  # the heads at which `svc` fails to build
    first_built, second_built, first_stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
    overlap = False
    runs: list[tuple[str, str, list[str]]] = []

    async def harness(co: Path, base: str, head: str, out: Path, modules: list[str], cfg: Any):
        runs.append((base, head, list(modules)))
        if overlap and head == b:  # the first pass, until the second has read the key
            first_built.set()
            await asyncio.wait_for(second_built.wait(), 30)
        elif overlap and head == d:  # the second, until the first has stopped
            second_built.set()
            await asyncio.wait_for(first_stopped.wait(), 30)
        whole = base == "--full" or mod in windows[base, head]
        paths = files_at[head] if whole else [p for p in windows[base, head] if p != mod]
        if not paths:
            (out / "svc.skip").touch()
            return Unmasked(b"skip svc (no Go change in window)\n")
        if head in failing:
            return Unmasked(b"skip svc: scip-go failed: x\n")
        files = [_symbol_file(p, f"{Path(p).stem}.{head[0]}").model_dump() for p in paths]
        (out / "svc.json").write_text(
            json.dumps({"delta_version": 1, "commit": head, "files": files})
        )
        return Unmasked(b"done svc\n")

    async def changed(co: Path, base: str, head: str, *, deleted_only: bool = False) -> list[str]:
        return [] if deleted_only else windows[base, head]

    monkeypatch.setattr(go_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(go_worker, "git", AsyncMock())
    monkeypatch.setattr(go_worker, "_run_harness", harness)
    monkeypatch.setattr(go_worker, "_module_dirs", AsyncMock(return_value=["svc"]))
    monkeypatch.setattr(go_worker, "_workspace_dirs", AsyncMock(return_value=[]))
    monkeypatch.setattr(go_worker, "_changed_paths", changed)
    monkeypatch.setattr(go_worker, "_tracked_files", AsyncMock(return_value=[mod, old]))
    cfg = repo_config(org=org, namespace=ns, scip_producer="go")

    async def native_pass(head: str) -> bool:
        await repo.set_state(org, ns, "git_head", head)
        async with tier_rows(key, org, ns):  # as `run_tier` runs each entry
            return await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())

    with pytest.raises(TierDegraded):
        await native_pass(b)
    assert await repo.get_state(org, ns, go_worker.RETRY) == json.dumps({"svc": a})
    failing, overlap = ({d} if second == "fails" else set()), True
    if added:
        _fast_tier_writes(ch_client, org, ns, added, _ago(30))  # `d` adds `new.go`
    move = go_worker._move_watermark

    mark_stale = scip_delta._mark_stale

    async def stopped(repo: CodeRepo, cfg: Any, target: str, *args: Any) -> None:
        if target == b:  # the first pass stops after its apply
            raise TimeoutError("move")
        await move(repo, cfg, target, *args)

    async def unmarked(repo: Any, org: str, ns: str, tier: str, commit: str, *args, **kw):
        if commit == b:  # the first pass stops in its apply, its rows written
            raise TimeoutError("marks")
        return await mark_stale(repo, org, ns, tier, commit, *args, **kw)

    with monkeypatch.context() as patch:
        if first == "move":
            patch.setattr(go_worker, "_move_watermark", stopped)
        else:
            patch.setattr(scip_delta, "_mark_stale", unmarked)
        started = asyncio.create_task(native_pass(b))
        await asyncio.wait_for(first_built.wait(), 30)  # it read its target and the key
        later = asyncio.create_task(native_pass(d))
        with pytest.raises(TimeoutError, match=first):
            await started
        assert await repo.get_state(org, ns, go_worker.RETRY) == json.dumps({"svc": ""})
        assert await _names(repo, org, ns, old) == {"old.b"}
        first_stopped.set()
        if second == "fails":
            with pytest.raises(TierDegraded):
                await later
        else:
            assert await later
    assert (a, d, ["svc"]) in runs
    assert await repo.get_state(org, ns, key) == d
    assert await repo.get_state(org, ns, go_worker.RETRY) == json.dumps({"svc": ""})
    assert await _names(repo, org, ns, old) == {"old.b"}
    assert await repo.scip_stale_paths(org, ns, [old]) == {old}
    failing, overlap = set(), False
    assert await native_pass(d)
    assert ("--full", d, ["svc"]) in runs
    assert await _names(repo, org, ns, old) == {"old.d"}
    assert await repo.get_state(org, ns, go_worker.RETRY) == ""
    assert await repo.scip_stale_marks(org, ns, "go") == set()
    assert await repo.scip_stale_paths(org, ns, [old, *added]) == set()


# `b` changes `svc`'s file, and `svc` fails to build there; `d` puts it back and changes
# `lib`'s file alone
_SVC, _LIB = "svc/old.go", "lib/other.go"
_A, _B, _D = (n * 40 for n in "abd")
_SVC_WINDOWS = {(_A, _B): [_SVC], (_A, _D): [_LIB]}


async def _svc_fails_at_b(
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    org: str,
    ns: str,
    holds: dict[str, Any],
) -> tuple[CodeRepo, Any, list[tuple[str, str, list[str]]]]:
    """A namespace that runs only Go, `svc` and `lib` built at `a` (`_SVC_WINDOWS`; a full
    run builds each module's file). A native pass to a head, as `run_tier` runs each
    entry, and the runs its harness gets (base, head, modules); a run to a head that
    `holds` names awaits it first."""
    from server.code.app.index.entry_lock import tier_rows

    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [_SVC, _LIB], _ago(180))
    files = [_symbol_file(_SVC, "svc.a"), _symbol_file(_LIB, "lib.a")]
    await apply_delta(repo, org, ns, ScipDelta(commit=_A, files=files), tier="go")
    key = go_worker.WATERMARK
    await _tiers_ran(repo, org, ns, _ago(120), [key], monkeypatch, commit=_A)
    _fast_tier_writes(ch_client, org, ns, [_SVC, _LIB], _ago(30))  # `b` and `d` rewrite them
    runs: list[tuple[str, str, list[str]]] = []

    async def harness(co: Path, base: str, head: str, out: Path, modules: list[str], cfg: Any):
        runs.append((base, head, list(modules)))
        if head in holds:
            await holds[head]()
        log = ""
        for m in modules:
            changed = (_SVC, _LIB) if base == "--full" else _SVC_WINDOWS[base, head]
            paths = [p for p in changed if p.startswith(f"{m}/")]
            if not paths:
                (out / f"{m}.skip").touch()
                log += f"skip {m} (no Go change in window)\n"
            elif (m, head) == ("svc", _B):
                log += f"skip {m}: scip-go failed: x\n"
            else:
                files = [_symbol_file(p, f"{m}.{head[0]}").model_dump() for p in paths]
                delta = {"delta_version": 1, "commit": head, "files": files}
                (out / f"{m}.json").write_text(json.dumps(delta))
                log += f"done {m}\n"
        return Unmasked(log.encode())

    async def changed(co: Path, base: str, head: str, *, deleted_only: bool = False) -> list[str]:
        return [] if deleted_only else _SVC_WINDOWS[base, head]

    monkeypatch.setattr(go_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(go_worker, "git", AsyncMock())
    monkeypatch.setattr(go_worker, "_run_harness", harness)
    monkeypatch.setattr(go_worker, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(go_worker, "_workspace_dirs", AsyncMock(return_value=[]))
    monkeypatch.setattr(go_worker, "_changed_paths", changed)
    cfg = repo_config(org=org, namespace=ns, scip_producer="go")

    async def native_pass(head: str) -> bool:
        await repo.set_state(org, ns, "git_head", head)
        async with tier_rows(key, org, ns):
            return await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())

    return repo, native_pass, runs


def _stop_at(patch: pytest.MonkeyPatch, repo: CodeRepo, stop: str, task: str | None = None) -> None:
    """Make the pass the `task` of that name runs (any, for None) stop at `stop`: before it
    records a failed module (`_owe_before_move`), at the key's write of it, at the write of
    the module's unbuilt marks, or at its move."""
    set_state, set_states = repo.set_state, repo.set_states

    def ours() -> bool:
        current = asyncio.current_task()
        return task is None or (current is not None and current.get_name() == task)

    async def stop_retry(org: str, ns: str, state_key: str, value: str, *args: Any, **kw: Any):
        if ours() and state_key == go_worker.RETRY and value:
            raise TimeoutError(stop)
        return await set_state(org, ns, state_key, value, *args, **kw)

    async def stop_marks(org: str, ns: str, values: Mapping[str, str], *args: Any, **kw: Any):
        if ours() and any(v.startswith("unbuilt:") for v in values.values()):
            raise TimeoutError(stop)
        return await set_states(org, ns, values, *args, **kw)

    move = go_worker._move_watermark

    async def stop_move(repo: CodeRepo, cfg: Any, target: str, *args: Any) -> None:
        if ours():
            raise TimeoutError(stop)
        await move(repo, cfg, target, *args)

    if stop == "before":
        patch.setattr(go_worker, "_owe_before_move", AsyncMock(side_effect=TimeoutError(stop)))
    elif stop == "retry":
        patch.setattr(repo, "set_state", stop_retry)
    elif stop == "marks":
        patch.setattr(repo, "set_states", stop_marks)
    else:
        patch.setattr(go_worker, "_move_watermark", stop_move)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["before", "retry", "marks"])
async def test_a_pass_that_stops_at_any_write_of_a_failed_module_leaves_no_mark_unowed(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stop: str
) -> None:
    """`svc` fails to build at `b`, and the pass stops before it records the module's
    retry, at that write, or at the write of `svc/old.go`'s unbuilt mark: a mark is
    written only once the key owes the module from `a`. `d` puts the file back and
    changes `lib`'s alone. The passes at `d` leave the file current, with no mark and no
    retry: the first runs `svc` from `a` when the key owes it, finds nothing to build and
    ends any mark."""
    org, ns = unique_org("scip-go-stop-owed"), "code-go-stop-owed"
    repo, native_pass, _runs = await _svc_fails_at_b(ch_client, monkeypatch, tmp_path, org, ns, {})
    with monkeypatch.context() as patch:
        _stop_at(patch, repo, stop)
        with pytest.raises(TimeoutError, match=stop):
            await native_pass(_B)
    assert await repo.get_state(org, ns, go_worker.WATERMARK) == _A
    owed = await repo.get_state(org, ns, go_worker.RETRY)
    marked = await repo.scip_stale_marks(org, ns, "go", value=f"unbuilt:{_A}")
    assert owed == (json.dumps({"svc": _A}) if stop == "marks" else "")
    assert marked == set()
    for _ in range(2):
        assert await native_pass(_D)
    assert await repo.get_state(org, ns, go_worker.WATERMARK) == _D
    assert await repo.get_state(org, ns, go_worker.RETRY) == ""
    assert await repo.scip_stale_marks(org, ns, "go") == set()
    assert await repo.scip_stale_paths(org, ns, [_SVC, _LIB]) == set()
    assert await _names(repo, org, ns, _LIB) == {"lib.d"}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["after", "while-it-builds", "moved", "in-full"])
async def test_a_retried_module_whose_go_mod_the_branch_took_out_again_leaves_no_mark_unowed(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    """The root module holds `svc/old.go` at `a`. `b` adds `svc/go.mod`, `svc` fails from
    `a`, and its pass writes the file's unbuilt mark and stops before its move. `d` takes
    the manifest out again and changes `lib/other.go` alone: the window from `a` names
    nothing of `svc`, which is no module of `d`, and the root holds the file again. The
    pass at `d` runs the root from `a` in `svc`'s place, which finds nothing to build and
    ends the mark, and leaves the key empty; the next pass at `d` has nothing to do, and
    the file reads current with the rows the root built at `a`. Where the pass at `d`
    runs while the one at `b` builds, as where no lease keeps them apart (the ClickHouse
    authority), it reads the key empty and builds `lib` alone, and its claim finds `svc`
    owed from `a`: its move leaves the root owed from `a` in `svc`'s place, the file
    stale, and the next pass at `d` runs the root from `a` and ends the mark. Where the
    pass at `b` moves, the window from `b` names the manifest's removal and hands the file
    on to the root: the pass at `d` runs the root from `b` beside `lib`, not in full, and
    the root's build at `d` applies the file and ends its mark. Where the key owes `svc`
    in full by then, as a retry of it from `a` writes before its apply (`_owe_whole`),
    the pass at `d` reads the file's mark from `a` as one of `svc`'s, runs the root in
    full in `svc`'s place, and the root's build at `d` applies the file and ends the mark."""
    from server.code.app.index.entry_lock import tier_rows

    overlap, moved, in_full = case == "while-it-builds", case == "moved", case == "in-full"

    org, ns = unique_org("scip-go-unmoduled"), "code-go-unmoduled"
    repo = await _repo()
    a, b, d = (n * 40 for n in "abd")
    mod, old, other = "svc/go.mod", "svc/old.go", "lib/other.go"
    _fast_tier_writes(ch_client, org, ns, [old, other], _ago(180))
    files = [_symbol_file(old, "root.a"), _symbol_file(other, "lib.a")]
    await apply_delta(repo, org, ns, ScipDelta(commit=a, files=files), tier="go")
    key = go_worker.WATERMARK
    await _tiers_ran(repo, org, ns, _ago(120), [key], monkeypatch, commit=a)
    _fast_tier_writes(ch_client, org, ns, [mod], _ago(60))  # `b` adds the manifest
    _fast_tier_writes(ch_client, org, ns, [other], _ago(30))  # `d` changes `lib`'s file
    windows = {(a, b): [mod], (a, d): [other], (b, d): [mod, other]}
    dirs = {b: ["", "lib", "svc"], d: ["", "lib"]}
    heads: dict[str, str] = {}  # each pass's target, by the name of the task that runs it
    runs: list[tuple[str, str, list[str]]] = []
    b_built, d_built, b_stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def at() -> str:
        task = asyncio.current_task()
        return heads[task.get_name() if task else ""]

    def module_of(path: str, head: str) -> str:
        return go_worker._nearest(path, set(dirs[head])) or ""

    async def harness(co: Path, base: str, head: str, out: Path, modules: list[str], cfg: Any):
        runs.append((base, head, list(modules)))
        if overlap and head == b:  # until the pass at `d` has read the key
            b_built.set()
            await asyncio.wait_for(d_built.wait(), 30)
        elif overlap and not b_stopped.is_set():  # until the pass at `b` has stopped
            d_built.set()
            await asyncio.wait_for(b_stopped.wait(), 30)
        log = ""
        # a full run's every file, or the window's and those a module it removed hands on
        window = [old, other] if base == "--full" else windows[base, head]
        handed = [old] if mod in window and "svc" not in dirs[head] else []
        for m in modules:
            name = "" if m == "." else m
            whole = f"{name}/go.mod" in window
            paths = [p for p in {*window, *handed} if p.endswith(".go") and module_of(p, head) == m]
            if not (paths or whole):
                (out / f"{name}.skip").touch()
                log += f"skip {m} (no Go change in window)\n"
            elif m == "svc":
                log += f"skip {m}: scip-go failed: x\n"
            else:
                owner = "root" if m == "." else m
                built = [_symbol_file(p, f"{owner}.{head[0]}").model_dump() for p in paths]
                delta = {"delta_version": 1, "commit": head, "files": built}
                (out / f"{name}.json").write_text(json.dumps(delta))
                log += f"done {m}\n"
        return Unmasked(log.encode())

    async def changed(co: Path, base: str, head: str, *, deleted_only: bool = False) -> list[str]:
        return [] if deleted_only else windows[base, head]

    async def module_dirs(co: Path) -> list[str]:
        return dirs[at()]

    async def tracked(co: Path, modules: set[str]) -> list[str]:  # under their directories
        held = [mod, old] if at() == b else [old]
        return [p for p in held if any(m == "." or p.startswith(f"{m}/") for m in modules)]

    monkeypatch.setattr(go_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(go_worker, "git", AsyncMock())
    monkeypatch.setattr(go_worker, "_run_harness", harness)
    monkeypatch.setattr(go_worker, "_module_dirs", module_dirs)
    monkeypatch.setattr(go_worker, "_workspace_dirs", AsyncMock(return_value=[]))
    monkeypatch.setattr(go_worker, "_changed_paths", changed)
    monkeypatch.setattr(go_worker, "_tracked_files", tracked)
    cfg = repo_config(org=org, namespace=ns, scip_producer="go")

    async def native_pass(to: str) -> bool:
        task = asyncio.current_task()
        heads[task.get_name() if task else ""] = to
        await repo.set_state(org, ns, "git_head", to)
        async with tier_rows(key, org, ns):  # as `run_tier` runs each entry
            return await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())

    with monkeypatch.context() as patch:
        if not moved:
            _stop_at(patch, repo, "move", task="at-b")
        started = asyncio.create_task(native_pass(b), name="at-b")
        if overlap:
            await asyncio.wait_for(b_built.wait(), 30)  # it read its target and the key
            later = asyncio.create_task(native_pass(d), name="at-d")
        with pytest.raises(
            TierDegraded if moved else TimeoutError, match="svc" if moved else "move"
        ):
            await started
        b_stopped.set()
        assert await repo.get_state(org, ns, go_worker.RETRY) == json.dumps({"svc": a})
        assert await repo.scip_stale_marks(org, ns, "go", value=f"unbuilt:{a}") == {old}
        if in_full:
            await repo.set_state(org, ns, go_worker.RETRY, json.dumps({"svc": ""}))
        if overlap:
            assert await later
    if overlap:
        assert runs[1:] == [(a, d, ["lib"])]
        assert await repo.get_state(org, ns, key) == d
        assert await repo.get_state(org, ns, go_worker.RETRY) == json.dumps({".": a})
        assert await repo.scip_stale_paths(org, ns, [old, other]) == {old}
    else:
        assert await repo.get_state(org, ns, key) == (b if moved else a)
    for _ in range(2):
        assert await asyncio.create_task(native_pass(d), name="at-d")
    assert await repo.get_state(org, ns, key) == d
    assert await repo.get_state(org, ns, go_worker.RETRY) == ""
    assert await repo.scip_stale_marks(org, ns, "go") == set()
    assert await repo.scip_stale_paths(org, ns, [old, other]) == set()
    after = {
        "after": [(a, d, [".", "lib"])],
        "while-it-builds": [(a, d, ["lib"]), (a, d, ["."])],
        "moved": [(b, d, [".", "lib"])],
        "in-full": [("--full", d, ["."]), (a, d, ["lib"])],
    }
    assert runs[1:] == after[case]
    assert await _names(repo, org, ns, old) == {"root.d" if moved or in_full else "root.a"}
    assert await _names(repo, org, ns, other) == {"lib.d"}


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["move", "marks"])
async def test_a_retry_another_pass_records_while_a_pass_builds_outlives_that_pass_s_move(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, first: str
) -> None:
    """Two passes run at once from `a`, as where no lease keeps them apart (the ClickHouse
    authority): one at `b`, one at `d`, which reads the retry key, empty, while the first
    builds. `svc` fails at `b`: the first records it owed from `a` and stops before its
    move, or at the write of `svc/old.go`'s unbuilt mark. The second builds `lib` alone,
    and its claim finds `svc` owed: no run of it built `svc` from `a`, so its move leaves
    `svc` owed, and the file stale by any mark the first wrote. The next pass at `d` runs
    `svc` from `a`, finds nothing to build, and the file reads current with no retry."""
    org, ns = unique_org("scip-go-carry"), "code-go-carry"
    first_built, second_built, first_stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold_first() -> None:  # until the second has read the key
        first_built.set()
        await asyncio.wait_for(second_built.wait(), 30)

    async def hold_second() -> None:  # until the first has stopped
        second_built.set()
        await asyncio.wait_for(first_stopped.wait(), 30)

    holds = {_B: hold_first, _D: hold_second}
    repo, native_pass, runs = await _svc_fails_at_b(
        ch_client, monkeypatch, tmp_path, org, ns, holds
    )
    with monkeypatch.context() as patch:
        _stop_at(patch, repo, first, task="first")
        started = asyncio.create_task(native_pass(_B), name="first")
        await asyncio.wait_for(first_built.wait(), 30)  # it read its target and the key
        later = asyncio.create_task(native_pass(_D), name="second")
        with pytest.raises(TimeoutError, match=first):
            await started
        assert await repo.get_state(org, ns, go_worker.RETRY) == json.dumps({"svc": _A})
        first_stopped.set()
        assert await later
    holds.clear()
    assert (_A, _D, ["lib"]) in runs
    marked = {_SVC} if first == "move" else set()
    assert await repo.get_state(org, ns, go_worker.WATERMARK) == _D
    assert await repo.get_state(org, ns, go_worker.RETRY) == json.dumps({"svc": _A})
    assert await repo.scip_stale_marks(org, ns, "go", value=f"unbuilt:{_A}") == marked
    assert await repo.scip_stale_paths(org, ns, [_SVC, _LIB]) == marked
    assert await native_pass(_D)
    assert (_A, _D, ["svc"]) in runs
    assert await repo.get_state(org, ns, go_worker.RETRY) == ""
    assert await repo.scip_stale_marks(org, ns, "go") == set()
    assert await repo.scip_stale_paths(org, ns, [_SVC, _LIB]) == set()
    assert await _names(repo, org, ns, _SVC) == {"svc.a"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "head"),
    [("", "e" * 40), ("", _D), (_A, "f" * 40), ("c" * 40, "f" * 40)],
    ids=["full-no-go-change", "full-lib-only", "base-built", "other-base-built"],
)
async def test_a_retry_entry_another_pass_writes_after_this_one_reads_the_key_stays_until_built(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entry: str, head: str
) -> None:
    """Another pass writes `svc` to the retry key once this one has read it, empty: owed in
    full, as a pass that wrote its rows and stopped leaves it, or from a commit. This
    pass's window changes no Go file (`e`), `lib`'s file alone (`d`), or `svc`'s (`f`),
    and `svc` then builds from `a`. Owed in full and built in full by no run, `svc` stays
    owed so past the move, and `svc/old.go`, which holds rows, is marked as a full run
    marks a module it did not build. Owed from `a`, the run from `a` builds it at `f` and
    the key is left empty. Owed from another commit, the pass owes `svc` in full before it
    applies `f`'s build of it, and leaves it so: a run from that commit answers for none of
    the rows this one wrote."""
    org, ns = unique_org("scip-go-taken"), "code-go-taken"
    repo, native_pass, _runs = await _svc_fails_at_b(ch_client, monkeypatch, tmp_path, org, ns, {})
    monkeypatch.setitem(_SVC_WINDOWS, (_A, "e" * 40), [])
    monkeypatch.setitem(_SVC_WINDOWS, (_A, "f" * 40), [_SVC])
    owe_first = go_worker._owe_first

    async def written_since(*args: Any, **kw: Any) -> list[str]:  # once the pass read it
        await repo.set_state(org, ns, go_worker.RETRY, json.dumps({"svc": entry}))
        return await owe_first(*args, **kw)

    monkeypatch.setattr(go_worker, "_owe_first", written_since)
    assert await native_pass(head)
    assert await repo.get_state(org, ns, go_worker.WATERMARK) == head
    owed = await repo.get_state(org, ns, go_worker.RETRY)
    marked = await repo.scip_stale_marks(org, ns, "go", value="unbuilt:")
    if entry == _A:
        assert (owed, marked) == ("", set())
        assert await _names(repo, org, ns, _SVC) == {"svc.f"}
    else:
        assert owed == json.dumps({"svc": ""})
        assert marked == ({_SVC} if entry == "" else set())


@pytest.mark.asyncio
async def test_a_retry_whose_base_another_pass_changed_is_owed_in_full_before_its_apply(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The key owes `svc` from `a` when the pass reads it, and from another commit once
    another pass wrote it there. The pass's run of `svc` from `a` builds it at `f`, and the
    pass stops in that apply: the key it leaves owes `svc` in full, as the rows the apply
    wrote are the build of neither base."""
    from server.code.app.index import scip_delta

    org, ns = unique_org("scip-go-rebased"), "code-go-rebased"
    repo, native_pass, _runs = await _svc_fails_at_b(ch_client, monkeypatch, tmp_path, org, ns, {})
    head = "f" * 40
    monkeypatch.setitem(_SVC_WINDOWS, (_A, head), [_SVC])
    await repo.set_state(org, ns, go_worker.RETRY, json.dumps({"svc": _A}))
    owe_first, apply = go_worker._owe_first, scip_delta.apply_delta

    async def written_since(*args: Any, **kw: Any) -> list[str]:  # once the pass read it
        await repo.set_state(org, ns, go_worker.RETRY, json.dumps({"svc": "c" * 40}))
        return await owe_first(*args, **kw)

    async def stopped(repo: CodeRepo, org: str, ns: str, delta: ScipDelta, **kw: Any) -> Any:
        if delta.commit == head:
            raise TimeoutError("apply")
        return await apply(repo, org, ns, delta, **kw)

    monkeypatch.setattr(go_worker, "_owe_first", written_since)
    monkeypatch.setattr(scip_delta, "apply_delta", stopped)
    with pytest.raises(TimeoutError, match="apply"):
        await native_pass(head)
    assert await repo.get_state(org, ns, go_worker.RETRY) == json.dumps({"svc": ""})


@pytest.mark.asyncio
async def test_a_full_retry_another_pass_rebased_is_written_back_in_full_before_its_apply(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The key owes `svc` in full when the pass reads it, and from `b` once another pass
    wrote it there. The pass's full run of `svc` writes it back in full before its apply,
    so a pass that stops in that apply leaves it owed so: the rows the apply wrote are
    the full run's, which a run from `b` does not answer for."""
    from server.code.app.index import scip_delta

    org, ns = unique_org("scip-go-full-rebased"), "code-go-full-rebased"
    repo, native_pass, runs = await _svc_fails_at_b(ch_client, monkeypatch, tmp_path, org, ns, {})
    await repo.set_state(org, ns, go_worker.RETRY, json.dumps({"svc": ""}))
    owe_first, apply = go_worker._owe_first, scip_delta.apply_delta

    async def written_since(*args: Any, **kw: Any) -> list[str]:  # once the pass read it
        await repo.set_state(org, ns, go_worker.RETRY, json.dumps({"svc": _B}))
        return await owe_first(*args, **kw)

    async def stopped(repo: CodeRepo, org: str, ns: str, delta: ScipDelta, **kw: Any) -> Any:
        if delta.commit == _D:
            raise TimeoutError("apply")
        return await apply(repo, org, ns, delta, **kw)

    monkeypatch.setattr(go_worker, "_owe_first", written_since)
    monkeypatch.setattr(scip_delta, "apply_delta", stopped)
    with pytest.raises(TimeoutError, match="apply"):
        await native_pass(_D)
    assert ("--full", _D, ["svc"]) in runs
    assert await repo.get_state(org, ns, go_worker.RETRY) == json.dumps({"svc": ""})


@pytest.mark.asyncio
async def test_a_module_owed_in_full_for_another_pass_s_rows_marks_a_file_that_pass_added(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The watermark is at `b`, `lib` owed in full and `svc` from `a`, whose build left
    `svc/x.go` out. Two passes run at once: one at `b`, one at `d`, which puts `a`'s
    `svc/go.mod` back. Each runs `lib` in full first, which reads every path with compiler
    rows. The first applies `lib`, holding the tier's rows, while the second, past its
    build of `lib`, waits for them; it then runs `svc` from `a`, owes it in full, applies
    `b`'s build of `x.go`, the file's first compiler rows, and stops before its move. The second
    builds `lib`, finds nothing to build in `svc` from `a`, and finds `svc` owed in full:
    the paths it marks are read under its claim, so `x.go`, whose rows hold `b`'s build, is
    marked and reads stale at `d` until the next full run of `svc`."""
    from server.code.app.index import entry_lock
    from server.code.app.index.entry_lock import tier_rows

    org, ns = unique_org("scip-go-overlap-rows"), "code-go-overlap-rows"
    repo = await _repo()
    a, b, d = (n * 40 for n in "abd")
    mod, old, x, lib = "svc/go.mod", "svc/old.go", "svc/x.go", "lib/y.go"
    windows = {(a, b): [mod], (a, d): [], (b, d): [mod]}
    _fast_tier_writes(ch_client, org, ns, [old, x, lib], _ago(180))
    files = [_symbol_file(old, "old.a"), _symbol_file(lib, "y.a")]
    await apply_delta(repo, org, ns, ScipDelta(commit=a, files=files), tier="go")
    key = go_worker.WATERMARK
    await _tiers_ran(repo, org, ns, _ago(120), [key], monkeypatch, commit=b)
    await repo.set_state(org, ns, go_worker.RETRY, json.dumps({"lib": "", "svc": a}))
    first_holds, second_waits = asyncio.Event(), asyncio.Event()
    overlap = True
    runs: list[tuple[str, str, list[str]]] = []

    async def harness(co: Path, base: str, head: str, out: Path, modules: list[str], cfg: Any):
        runs.append((base, head, list(modules)))
        if overlap and head == b and modules == ["svc"]:  # the first pass holds the rows
            first_holds.set()
            await asyncio.wait_for(second_waits.wait(), 30)
        (module,) = modules
        if module == "lib":
            paths = [lib]
        elif base == "--full" or mod in windows[base, head]:
            paths = [old, x]
        else:
            (out / "svc.skip").touch()
            return Unmasked(b"skip svc (no Go change in window)\n")
        files = [_symbol_file(p, f"{Path(p).stem}.{head[0]}").model_dump() for p in paths]
        delta = {"delta_version": 1, "commit": head, "files": files}
        (out / f"{module}.json").write_text(json.dumps(delta))
        return Unmasked(f"done {module}\n".encode())

    async def changed(co: Path, base: str, head: str, *, deleted_only: bool = False) -> list[str]:
        return [] if deleted_only else windows[base, head]

    def second_task() -> bool:
        task = asyncio.current_task()
        return task is not None and task.get_name() == "second"

    rowed, take_rows = repo.live_scip_rowed_paths, entry_lock._take_rows

    async def read_rowed(org: str, ns: str) -> set[str]:
        paths = await rowed(org, ns)
        if second_task():  # read before its claim, as a release that did so
            second_waits.set()
        return paths

    async def take(key: tuple[str, str, str]) -> Any:
        if second_task():  # it waits for the rows the first holds
            second_waits.set()
        return await take_rows(key)

    monkeypatch.setattr(go_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(go_worker, "git", AsyncMock())
    monkeypatch.setattr(go_worker, "_run_harness", harness)
    monkeypatch.setattr(go_worker, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(go_worker, "_workspace_dirs", AsyncMock(return_value=[]))
    monkeypatch.setattr(go_worker, "_changed_paths", changed)
    monkeypatch.setattr(go_worker, "_tracked_files", AsyncMock(return_value=[mod, old, x]))
    monkeypatch.setattr(repo, "live_scip_rowed_paths", read_rowed)
    monkeypatch.setattr(entry_lock, "_take_rows", take)
    cfg = repo_config(org=org, namespace=ns, scip_producer="go")

    async def native_pass(head: str) -> bool:
        await repo.set_state(org, ns, "git_head", head)
        async with tier_rows(key, org, ns):  # as `run_tier` runs each entry
            return await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())

    move = go_worker._move_watermark

    async def stopped(repo: CodeRepo, cfg: Any, target: str, *args: Any) -> None:
        if target == b:  # the first pass stops after its apply
            raise TimeoutError("move")
        await move(repo, cfg, target, *args)

    with monkeypatch.context() as patch:
        patch.setattr(go_worker, "_move_watermark", stopped)
        first = asyncio.create_task(native_pass(b), name="first")
        await asyncio.wait_for(first_holds.wait(), 30)  # it applied `lib`, and builds `svc`
        second = asyncio.create_task(native_pass(d), name="second")
        with pytest.raises(TimeoutError, match="move"):
            await first
        assert await repo.get_state(org, ns, go_worker.RETRY) == json.dumps({"lib": "", "svc": ""})
        assert await _names(repo, org, ns, x) == {"x.b"}
        assert await second
    assert (a, d, ["svc"]) in runs
    assert await repo.get_state(org, ns, key) == d
    assert await repo.get_state(org, ns, go_worker.RETRY) == json.dumps({"svc": ""})
    assert await _names(repo, org, ns, x) == {"x.b"}
    assert await repo.scip_stale_paths(org, ns, [x]) == {x}
    overlap = False
    assert await native_pass(d)
    assert ("--full", d, ["svc"]) in runs
    assert await _names(repo, org, ns, x) == {"x.d"}
    assert await repo.get_state(org, ns, go_worker.RETRY) == ""
    assert await repo.scip_stale_marks(org, ns, "go") == set()
    assert await repo.scip_stale_paths(org, ns, [old, x, lib]) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["leaves-out", "fails"])
async def test_a_full_run_reads_the_files_with_rows_under_its_claim(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, second: str
) -> None:
    """The watermark is at `b`, `lib` and `svc` owed in full, and `svc/x.go` holds no
    compiler row. Two passes run both in full at once: one at `b`, one at `d`. The first
    applies `lib`, holding the tier's rows, and waits until the second has read which
    files hold rows or waits for those rows; it then applies `b`'s build of `svc`, the
    first compiler rows of `x.go`, and stops before its move, an apply of the watermark's
    own commit, which no claim marks. At `d` the build of `svc` leaves `x.go` out, or
    fails. The second pass reads the files with rows under its claim, so `x.go`, whose
    rows hold `b`'s build, is marked at `d` as a skipped document, or as a module the full
    run did not build, and reads stale."""
    from server.code.app.index import entry_lock, scip_delta
    from server.code.app.index.entry_lock import tier_rows

    org, ns = unique_org("scip-go-full-claim"), "code-go-full-claim"
    repo = await _repo()
    b, d = "b" * 40, "d" * 40
    old, x, lib = "svc/old.go", "svc/x.go", "lib/y.go"
    _fast_tier_writes(ch_client, org, ns, [old, x, lib], _ago(180))
    files = [_symbol_file(old, "old.a"), _symbol_file(lib, "y.a")]
    await apply_delta(repo, org, ns, ScipDelta(commit="a" * 40, files=files), tier="go")
    key = go_worker.WATERMARK
    await _tiers_ran(repo, org, ns, _ago(120), [key], monkeypatch, commit=b)
    await repo.set_state(org, ns, go_worker.RETRY, json.dumps({"lib": "", "svc": ""}))
    first_holds, second_waits = asyncio.Event(), asyncio.Event()

    async def harness(co: Path, base: str, head: str, out: Path, modules: list[str], cfg: Any):
        assert (base, sorted(modules)) == ("--full", ["lib", "svc"])
        built = {"lib": [lib], "svc": [old, x] if head == b else [old]}
        if head == d and second == "fails":
            del built["svc"]
        for m, paths in built.items():
            files = [_symbol_file(p, f"{Path(p).stem}.{head[0]}").model_dump() for p in paths]
            delta = {"delta_version": 1, "commit": head, "files": files}
            (out / f"{m}.json").write_text(json.dumps(delta))
        log = "".join(f"done {m}\n" for m in built)
        return Unmasked((log if "svc" in built else f"{log}skip svc: scip-go failed: x\n").encode())

    def second_task() -> bool:
        task = asyncio.current_task()
        return task is not None and task.get_name() == "second"

    rowed, take_rows, apply = repo.live_scip_rowed_paths, entry_lock._take_rows, apply_delta

    async def read_rowed(org: str, ns: str) -> set[str]:
        paths = await rowed(org, ns)
        if second_task():
            second_waits.set()
        return paths

    async def take(key: tuple[str, str, str]) -> Any:
        if second_task():
            second_waits.set()
        return await take_rows(key)

    async def applied(repo: CodeRepo, org: str, ns: str, delta: ScipDelta, **kw: Any) -> Any:
        if delta.commit == b and x in delta.paths:  # the first pass, holding the rows
            first_holds.set()
            await asyncio.wait_for(second_waits.wait(), 30)
        return await apply(repo, org, ns, delta, **kw)

    monkeypatch.setattr(go_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(go_worker, "git", AsyncMock())
    monkeypatch.setattr(go_worker, "_run_harness", harness)
    monkeypatch.setattr(go_worker, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(go_worker, "_workspace_dirs", AsyncMock(return_value=[]))
    monkeypatch.setattr(go_worker, "_changed_paths", AsyncMock(return_value=[]))
    monkeypatch.setattr(repo, "live_scip_rowed_paths", read_rowed)
    monkeypatch.setattr(entry_lock, "_take_rows", take)
    monkeypatch.setattr(scip_delta, "apply_delta", applied)
    cfg = repo_config(org=org, namespace=ns, scip_producer="go")

    async def native_pass(head: str) -> bool:
        await repo.set_state(org, ns, "git_head", head)
        async with tier_rows(key, org, ns):  # as `run_tier` runs each entry
            return await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())

    move = go_worker._move_watermark

    async def stopped(repo: CodeRepo, cfg: Any, target: str, *args: Any) -> None:
        if target == b:  # the first pass stops after its apply
            raise TimeoutError("move")
        await move(repo, cfg, target, *args)

    with monkeypatch.context() as patch:
        patch.setattr(go_worker, "_move_watermark", stopped)
        first = asyncio.create_task(native_pass(b), name="first")
        await asyncio.wait_for(first_holds.wait(), 30)  # it applied `lib`
        later = asyncio.create_task(native_pass(d), name="second")
        with pytest.raises(TimeoutError, match="move"):
            await first
        assert await _names(repo, org, ns, x) == {"x.b"}
        if second == "fails":
            with pytest.raises(TierDegraded):
                await later
        else:
            assert await later
    assert await repo.get_state(org, ns, key) == d
    owed = json.dumps({"svc": ""}) if second == "fails" else ""
    assert await repo.get_state(org, ns, go_worker.RETRY) == owed
    assert await _names(repo, org, ns, x) == {"x.b"}
    assert await repo.scip_stale_paths(org, ns, [x]) == {x}
    if second == "fails":  # every file of `svc` with rows holds `b`'s build
        assert await repo.scip_stale_marks(org, ns, "go", value="unbuilt:") == {old, x}
    else:
        assert await repo.scip_stale_marks(org, ns, "go", value=d) == {x}


@pytest.mark.asyncio
async def test_a_retry_that_skips_the_document_of_a_marked_file_keeps_it_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` builds from the base it failed at, but its delta skips `a/x.go`'s document: the
    file's rows still describe its state at `1`, so the skipped document's mark replaces
    the one the failed run wrote, and the end of that one leaves it."""
    org, ns = unique_org("scip-go-skip"), "code-go-skip"
    repo, cfg, builds = await _go_partial_run(ch_client, monkeypatch, tmp_path, org, ns)
    builds["a"] = "skips"
    assert await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())
    assert await repo.get_state(org, ns, "scip_commit_go_retry") == ""
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == {GO_A}
    assert await repo.scip_stale_marks(org, ns, "go", value=C2) == {GO_A}


@pytest.mark.asyncio
async def test_a_go_work_change_runs_the_modules_below_it_and_one_that_fails_reads_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Modules `a` and `b` built at `1`. `2` adds only a root `go.work`, whose `replace`
    can retarget a dependency `a/x.go` calls into, and changes no Go file, so the fast tier
    writes no Go row. The pass runs both modules whole: `b` builds, `a` fails, and
    `a/x.go` reads stale, marked with the run's base, though the watermark moves to `2`.
    The next pass runs `a` again from `1`, builds it, and `a/x.go` reads current."""
    org, ns = unique_org("scip-go-work"), "code-go-work"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B], _ago(180))
    await apply_delta(
        repo, org, ns, ScipDelta(commit=C1, files=[_go_file(GO_A), _go_file(GO_B)]), tier="go"
    )
    await _tiers_ran(repo, org, ns, _ago(120), ["scip_commit_go"], monkeypatch, commit=C1)
    await repo.set_state(org, ns, "git_head", C2)
    builds = {"a": False, "b": True}
    runs: list[tuple[str, list[str]]] = []

    async def harness(co: Path, base: str, head: str, out: Path, modules: list[str], cfg: Any):
        runs.append((base, list(modules)))
        log = ""
        for m in modules:
            if not builds[m]:
                log += f"skip {m}: scip-go failed: x\n"
                continue
            files = [_go_file(p).model_dump() for p in (GO_A, GO_B) if p[0] == m]
            (out / f"{m}.json").write_text(
                json.dumps({"delta_version": 1, "commit": head, "files": files})
            )
            log += f"done {m}\n"
        return Unmasked(log.encode())

    async def tracked(co: Path, modules: set[str]) -> list[str]:
        return [p for p in ("go.work", "a/go.mod", GO_A, "b/go.mod", GO_B) if p[0] in modules]

    monkeypatch.setattr(go_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(go_worker, "git", AsyncMock())
    monkeypatch.setattr(go_worker, "_run_harness", harness)
    monkeypatch.setattr(go_worker, "_module_dirs", AsyncMock(return_value=["a", "b"]))
    monkeypatch.setattr(go_worker, "_changed_paths", AsyncMock(return_value=["go.work"]))
    monkeypatch.setattr(go_worker, "_tracked_files", tracked)
    cfg = repo_config(org=org, namespace=ns, scip_producer="go")
    with pytest.raises(TierDegraded):
        await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())
    assert runs == [(C1, ["a", "b"])]
    assert await repo.get_state(org, ns, "scip_commit_go") == C2
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == {GO_A}
    assert await repo.scip_stale_marks(org, ns, "go", value=f"unbuilt:{C1}") == {GO_A}
    builds["a"] = True
    assert await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())
    assert runs[1:] == [(C1, ["a"])]
    assert await repo.get_state(org, ns, "scip_commit_go_retry") == ""
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == set()
    assert await repo.scip_stale_marks(org, ns, "go") == set()


@pytest.mark.asyncio
async def test_the_files_written_after_a_watermark_are_all_while_it_is_unset_or_cleared(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("scip-written-after"), "code-written-after"
    repo = await _repo()
    upper = "c/Z.GO"

    async def written() -> list[str]:
        return await repo.paths_written_after(org, ns, "scip_commit_go", "go", limit=100)

    _fast_tier_writes(ch_client, org, ns, [GO_A, TS], _ago(180))
    _fast_tier_writes(ch_client, org, ns, [GO_B, upper], _ago(60))
    assert await written() == [GO_A, GO_B, upper]
    # the C++ tier's are the files no other tier's suffix names, whatever their name
    _fast_tier_writes(ch_client, org, ns, ["src/kernel.cu", "include/custom"], _ago(60))
    cxx = await repo.paths_written_after(org, ns, "scip_commit", "clang", limit=100)
    assert cxx == ["include/custom", "src/kernel.cu"]
    await _tiers_ran(repo, org, ns, _ago(120), ["scip_commit_go"], monkeypatch)
    assert await written() == [GO_B, upper]
    await _tiers_ran(repo, org, ns, _ago(30), ["scip_commit_go"], monkeypatch, commit="")
    assert await written() == [GO_A, GO_B, upper]
    ch_client.insert(  # the fast tier deletes `b/y.go`
        "loom.code_files",
        [[org, ns, GO_B, _ago(20).replace(tzinfo=UTC), _ago(20).replace(tzinfo=UTC)]],
        column_names=["org", "namespace", "path", "created_at", "tombstoned_at"],
    )
    assert await written() == [GO_A, upper]


@pytest.mark.asyncio
async def test_the_files_written_after_a_watermark_are_read_a_page_at_a_time(
    ch_client: Any,
) -> None:
    """In path order, from past `after`; `since` keeps the rows written at or after it."""
    org, ns = unique_org("scip-written-pages"), "code-written-pages"
    repo = await _repo()
    old, new, at = [f"a/{i}.go" for i in (0, 2, 4)], ["a/1.go", "a/3.GO"], _ago(10)
    _fast_tier_writes(ch_client, org, ns, old, _ago(180))
    _fast_tier_writes(ch_client, org, ns, new, at)

    async def page(after: str, since: datetime | None = None) -> list[str]:
        return await repo.paths_written_after(
            org, ns, "scip_commit_go", "go", limit=2, after=after, since=since
        )

    assert [await page(""), await page("a/1.go"), await page("a/3.GO")] == [
        ["a/0.go", "a/1.go"],
        ["a/2.go", "a/3.GO"],
        ["a/4.go"],
    ]
    assert await page("", since=at) == new
    assert await page("a/1.go", since=at) == ["a/3.GO"]
    assert await page("", since=at + timedelta(seconds=1)) == []


@pytest.mark.asyncio
async def test_the_files_with_a_compiler_row_written_since_a_version_are_read_a_page_at_a_time(
    ch_client: Any,
) -> None:
    """A compiler-tier symbol or edge from a file the tier owns, at the version or past it,
    counts the file, a tombstone too, in path order from past `after`: one only before it,
    a fast-tier symbol or another tier's file does not. The C++ tier owns the files no
    other tier's suffix names."""
    org, ns = unique_org("scip-written-since"), "code-written-since"
    repo = await _repo()
    since, gone = 10**18, _ago(5).replace(tzinfo=UTC)
    symbols = [
        ("scip", "a.ts", None, since + 1),
        ("scip", "c.TS", gone, since + 5),  # its removal
        ("scip", "d.ts", None, since - 1),
        ("treesitter", "g.ts", None, since + 1),
        ("scip", "h.go", None, since + 1),
        ("scip", "j.cu", None, since + 1),
        ("scip", "k", None, since + 1),
    ]
    ch_client.insert(
        "loom.code_symbols",
        [[org, ns, tier, p, f"sym:{p}", p, dead, v] for tier, p, dead, v in symbols],
        column_names=["org", "namespace", "tier", "qualified_name", "symbol_id", "path"]
        + ["tombstoned_at", "version"],
    )
    edges = [("b.ts", since + 1), ("f.ts", since - 10), ("f.ts", since + 2), ("i.ts", since - 5)]
    ch_client.insert(
        "loom.code_edges",
        [[org, ns, "scip", "calls", "sym:x", f"from:{p}", p, 1, v] for p, v in edges],
        column_names=["org", "namespace", "tier", "edge_kind", "to_symbol_id", "from_symbol_id"]
        + ["path", "line", "version"],
    )

    async def page(version: int, after: str = "", limit: int = 2) -> list[str]:
        return await repo.scip_paths_written_since(
            org, ns, version, "typescript", limit=limit, after=after
        )

    assert [await page(since), await page(since, "b.ts"), await page(since, "f.ts")] == [
        ["a.ts", "b.ts"],
        ["c.TS", "f.ts"],
        [],
    ]
    assert await page(0, limit=10) == ["a.ts", "b.ts", "c.TS", "d.ts", "f.ts", "i.ts"]
    cxx = await repo.scip_paths_written_since(org, ns, since, "clang", limit=10)
    assert cxx == ["j.cu", "k"]


@pytest.mark.asyncio
async def test_the_marks_ended_since_a_version_are_read_and_a_mark_in_force_is_not(
    ch_client: Any,
) -> None:
    """A tier's mark whose newest row ended it at the version or past it counts its file, in
    path order from past `after`; one ended before, one set since (a Go module's
    `unbuilt:` mark), one ended and set again since, and another tier's do not, so the
    unmoved apply's scan leaves those as they were written (`mark_unmoved_rows`)."""
    org, ns = unique_org("scip-marks-since"), "code-marks-since"
    repo = await _repo()
    since = 10**18
    rows = [
        ("go", "a.go", "", since + 1),
        ("go", "b.go", "", since + 2),
        ("go", "c.go", "", since - 1),  # ended before
        ("go", "d.go", f"unbuilt:{'a' * 40}", since + 1),  # set since: in force
        ("go", "e.go", "", since + 1),
        ("typescript", "f.ts", "", since + 1),
        ("go", "dir:x.go", "", since + 1),  # a path holding ':'
    ]
    again = [("go", "e.go", "b" * 40, since + 3)]  # ended, then set again since
    for written in (rows, again):  # two parts, as two writes leave them before a merge
        ch_client.insert(
            "loom.code_index_state",
            [[org, ns, f"scip_stale:{t}:{p}", v, ver] for t, p, v, ver in written],
            column_names=["org", "namespace", "state_key", "state_value", "version"],
        )

    async def page(after: str = "", limit: int = 2) -> list[str]:
        return await repo.scip_marks_written_since(org, ns, "go", since, limit=limit, after=after)

    assert [await page(), await page("b.go")] == [["a.go", "b.go"], ["dir:x.go"]]


@pytest.mark.asyncio
async def test_the_marks_of_given_paths_are_read_under_their_tier_or_every_tier() -> None:
    org, ns = unique_org("scip-marks-of-paths"), "code-marks-of-paths"
    repo = await _repo()
    await repo.set_states(
        org,
        ns,
        {
            "scip_stale:go:a/x.go": C1,
            "scip_stale:clang:src/core.cpp": C1,
            "scip_stale:go:b/y.go": "",
        },
    )
    asked = [GO_A, GO_B, CPP, "c/z.go"]
    assert await repo.scip_stale_marks(org, ns, "go", paths=asked) == {GO_A}
    assert await repo.scip_stale_marks(org, ns, paths=asked) == {GO_A, CPP}
    assert await repo.scip_stale_marks(org, ns, paths=[]) == set()


async def _upload(
    repo: CodeRepo,
    org: str,
    ns: str,
    commit: str,
    *paths: str,
    producer: str = "go",
    files: list[ScipFile] | None = None,
    deleted: list[str] | None = None,
) -> str:
    """The batch the Go producer uploads for a module it built (`run_go_monorepo_delta.sh`
    in upload mode): the module's full index at `commit`, staged as `code.scip_ingest`
    stages it, with `files` beside a symbol of each of `paths`, deleting `deleted`.
    Returns the batch's id."""
    held = [*(_go_file(p) for p in paths), *(files or [])]
    payload = ScipDelta(commit=commit, files=held, deleted_files=deleted or []).model_dump_json()
    batch = uuid.uuid4().hex
    digest = hashlib.sha256(payload.encode()).hexdigest()
    await repo.insert_scip_part(org, ns, batch, 0, payload, digest)
    await repo.upsert_scip_batch(
        org, ns, batch, commit_sha=commit, total_parts=1, producer=producer
    )
    return batch


async def _apply_uploads(org: str, monkeypatch: pytest.MonkeyPatch, at: datetime | None) -> None:
    """A `code_scip_apply` pass over the batches `org` staged, writing at `at`, or now
    when it is None."""
    result = scip_apply.CodeScipApplyResult()
    with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
        if at is not None:
            patch.setattr(store_base, "_now", lambda: at)
            patch.setattr(scip_apply, "naive_utc_now_seconds", lambda: at)
        await scip_apply._run(result)
    assert not result.errors


async def _go_partial_upload(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, org: str, ns: str
) -> CodeRepo:
    """A namespace that runs only Go, uploaded at `1`: the branch moves to `2`, changing a
    file in module `a` and one in module `b`, and the producer's run at `2` uploads `b`
    alone, as `a` fails to build."""
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B], _ago(180))
    await _upload(repo, org, ns, C1, GO_A)
    await _upload(repo, org, ns, C1, GO_B)
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == set()
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B], _ago(60))
    await _upload(repo, org, ns, C2, GO_B)
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert await repo.get_state(org, ns, "scip_commit_go") == C2
    return repo


@pytest.mark.asyncio
async def test_a_go_module_a_partial_upload_left_out_reads_stale_until_its_batch_applies(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("scip-go-upload"), "code-go-upload"
    repo = await _go_partial_upload(ch_client, monkeypatch, org, ns)
    # `b`'s batch moved the watermark past `a`'s change without applying it
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == {GO_A}
    assert await repo.scip_stale_marks(org, ns, "go", value=C2) == {GO_A}
    # the producer's next run builds `a`
    await _upload(repo, org, ns, C2, GO_A)
    await _apply_uploads(org, monkeypatch, _ago(20))
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == set()
    assert await repo.scip_stale_marks(org, ns, "go") == set()


@pytest.mark.asyncio
async def test_a_go_module_whose_go_mod_changed_reads_stale_when_a_partial_upload_leaves_it_out(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Modules `a`, `a/sub` and `b` uploaded at `1`. At `2` the branch changes only
    `a/go.mod`, which can move every callee `a/x.go` resolves in a dependency, and
    `b/y.go`; the fast tier writes those two files again, not `a/x.go`. The producer's
    run at `2` uploads `b` alone, as `a` fails to build: `a/x.go` holds the rows `1`'s
    `go.mod` resolved, so `b`'s move marks it, while `a/sub/z.go`, of a module whose own
    `go.mod` did not change, keeps reading current. `a`'s batch ends the mark."""
    nested = "a/sub/z.go"
    org, ns = unique_org("scip-go-upload-mod"), "code-go-upload-mod"
    repo = await _repo()
    manifests = ["a/go.mod", "a/sub/go.mod", "b/go.mod"]
    _fast_tier_writes(ch_client, org, ns, [GO_A, nested, GO_B, *manifests], _ago(180))
    for path in (GO_A, nested, GO_B):
        await _upload(repo, org, ns, C1, path)
    await _apply_uploads(org, monkeypatch, _ago(120))
    _fast_tier_writes(ch_client, org, ns, [GO_B, "a/go.mod"], _ago(60))
    await _upload(repo, org, ns, C2, GO_B)
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert await repo.get_state(org, ns, "scip_commit_go") == C2
    assert await repo.scip_stale_paths(org, ns, [GO_A, nested, GO_B]) == {GO_A}
    assert await repo.scip_stale_marks(org, ns, "go", value=C2) == {GO_A}
    await _upload(repo, org, ns, C2, GO_A)
    await _apply_uploads(org, monkeypatch, _ago(20))
    assert await repo.scip_stale_paths(org, ns, [GO_A, nested, GO_B]) == set()
    assert await repo.scip_stale_marks(org, ns, "go") == set()


@pytest.mark.asyncio
async def test_a_go_mod_change_the_fast_tier_indexed_before_the_last_move_marks_its_module(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """As above, but the fast tier indexed `2`, which changes only `a/go.mod` and `b/y.go`,
    before the batches of `1` applied, so the `go.mod` row is older than the watermark's
    stamp. `b`'s batch of `2` reads the window from `1` in the entry's mirror: it marks
    `a/x.go`, and `a/sub/z.go` keeps reading current."""
    nested = "a/sub/z.go"
    root = tmp_path / "mirror"
    go_mod = "module example.com/a\n\ngo 1.22\n"
    c = _commits(
        root,
        [
            (
                "1",
                {
                    "a/go.mod": go_mod,
                    GO_A: "package a\n",
                    "a/sub/go.mod": "module example.com/a/sub\n",
                    nested: "package sub\n",
                    "b/go.mod": "module example.com/b\n",
                    GO_B: "package b\n",
                },
            ),
            (
                "2",
                {
                    "a/go.mod": go_mod + "\nrequire example.com/dep v1.2.0\n",
                    GO_B: "package b\n\n// 2\n",
                },
            ),
        ],
    )
    org, ns = unique_org("scip-go-mod-early"), "code-go-mod-early"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = ["a/go.mod", GO_A, "a/sub/go.mod", nested, "b/go.mod", GO_B]
    blobs = {p: _git(root, "rev-parse", f"{c['2']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["2"], blobs)
    for path in (GO_A, nested, GO_B):
        await _upload(repo, org, ns, c["1"], path)
    await _apply_uploads(org, monkeypatch, _ago(120))
    await _upload(repo, org, ns, c["2"], GO_B)
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert await repo.get_state(org, ns, "scip_commit_go") == c["2"]
    assert await repo.scip_stale_paths(org, ns, [GO_A, nested, GO_B]) == {GO_A}
    assert await repo.scip_stale_marks(org, ns, "go", value=c["2"]) == {GO_A}


@pytest.mark.asyncio
async def test_a_go_batch_whose_mirror_lacks_its_commit_marks_every_file_it_does_not_hold(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`2` changes `a/go.mod` and `b/y.go`, and `3` only `b/y.go`. `b`'s batch of `2`
    applies on a host whose mirror lacks `2`, before the fast tier indexed it, so no read
    finds the changed manifest: the window is unknown, and the batch marks at `2` each Go
    file with compiler rows it does not hold, `a/x.go` and the nested module's
    `a/sub/z.go`, and moves. Once the mirror holds `2`, `a`'s batch of `2` applies
    `a/x.go` and ends its mark; the nested module, which no batch of `2` builds, keeps its
    own. The fast tier then writes `a/go.mod` again, and `b`'s batch of `3` leaves
    `a/x.go`, whose last build read the `go.mod` as `3` holds it, unmarked."""
    nested = "a/sub/z.go"
    root = tmp_path / "mirror"
    go_mod = "module example.com/a\n\ngo 1.22\n"
    c = _commits(
        root,
        [
            (
                "1",
                {
                    "a/go.mod": go_mod,
                    GO_A: "package a\n",
                    "a/sub/go.mod": "module example.com/a/sub\n",
                    nested: "package sub\n",
                    "b/go.mod": "module example.com/b\n",
                    GO_B: "package b\n",
                },
            ),
            ("2", {"a/go.mod": go_mod + "\nrequire example.com/dep v1.2.0\n", GO_B: "// 2\n"}),
            ("3", {GO_B: "// 3\n"}),
        ],
    )
    behind = _behind(root, c["1"])
    org, ns = unique_org("scip-go-mod-missed"), "code-go-mod-missed"
    _entry(monkeypatch, org, ns, str(behind))
    repo = await _repo()
    paths = ["a/go.mod", GO_A, "a/sub/go.mod", nested, "b/go.mod", GO_B]
    blobs = {p: _git(root, "rev-parse", f"{c['1']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(200), c["1"], blobs)
    for path in (GO_A, nested, GO_B):
        await _upload(repo, org, ns, c["1"], path)
    await _apply_uploads(org, monkeypatch, _ago(180))
    await _upload(repo, org, ns, c["2"], GO_B)
    await _apply_uploads(org, monkeypatch, _ago(150))
    assert await repo.get_state(org, ns, "scip_commit_go") == c["2"]
    assert await repo.scip_stale_marks(org, ns, "go", value=c["2"]) == {GO_A, nested}
    _entry(monkeypatch, org, ns, str(root / ".git"))
    await _upload(repo, org, ns, c["2"], GO_A)
    await _apply_uploads(org, monkeypatch, _ago(140))
    assert await repo.scip_stale_marks(org, ns, "go", value=c["2"]) == {nested}
    at_3 = {p: _git(root, "rev-parse", f"{c['3']}:{p}") for p in ("a/go.mod", GO_B)}
    _fast_tier_writes(ch_client, org, ns, ["a/go.mod", GO_B], _ago(120), c["3"], at_3)
    await _upload(repo, org, ns, c["3"], GO_B)
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, "scip_commit_go") == c["3"]
    assert await repo.scip_stale_marks(org, ns, "go") == {nested}
    assert await repo.scip_stale_paths(org, ns, [GO_A, nested, GO_B]) == {nested}


def _two_symbols(path: str, end: int) -> ScipFile:
    """`path` with a symbol that stays as it is and one that ends at line `end`."""
    kept = ScipSymbol(qualified_name=f"{path}::kept", line_start=1, line_end=2)
    moved = ScipSymbol(qualified_name=f"{path}::moved", line_start=3, line_end=end)
    return ScipFile(path=path, symbols=[kept, moved])


@pytest.mark.asyncio
@pytest.mark.parametrize("indexed", ["before-b", "after-b", "past-it"])
async def test_a_go_mod_change_leaves_a_file_whose_last_build_read_the_batch_s_go_mod(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, indexed: str
) -> None:
    """Both modules built at `1`; `2` changes only `a/go.mod`, `3` only `b/y.go`. `a`'s
    batch of `2` applies `a/x.go`, one of whose symbols moves while the other stays, so its
    rows hold `1` and `2`, and the newest, `2`'s, names its last build. The fast tier
    indexes `a/go.mod` at `2` before `b`'s batch of `2` applies, or after it, and then
    `b`'s batch of `3` applies: that build read the `go.mod` that `2` and `3` hold, so no
    batch marks `a/x.go`, and it reads current. Where the fast tier indexed `a/go.mod` at
    `4`, which changes it again, before `b`'s batch of `2`, no build read that change: the
    batch marks `a/x.go`."""
    root = tmp_path / "mirror"
    go_mod = "module example.com/a\n\ngo 1.22\n"
    c = _commits(
        root,
        [
            (
                "1",
                {"a/go.mod": go_mod, GO_A: "package a\n", "b/go.mod": "module example.com/b\n"}
                | {GO_B: "package b\n"},
            ),
            ("2", {"a/go.mod": go_mod + "\nrequire example.com/dep v1.2.0\n"}),
            ("3", {GO_B: "package b\n\n// 3\n"}),
            ("4", {"a/go.mod": go_mod + "\nrequire example.com/dep v1.3.0\n"}),
        ],
    )
    org, ns = unique_org("scip-go-mod-built"), "code-go-mod-built"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = ["a/go.mod", GO_A, "b/go.mod", GO_B]
    blobs = {p: _git(root, "rev-parse", f"{c['1']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(200), c["1"], blobs)
    await _upload(repo, org, ns, c["1"], files=[_two_symbols(GO_A, 4)])
    await _upload(repo, org, ns, c["1"], GO_B)
    await _apply_uploads(org, monkeypatch, _ago(180))
    await _upload(repo, org, ns, c["2"], files=[_two_symbols(GO_A, 5)])
    await _apply_uploads(org, monkeypatch, _ago(150))
    assert await repo.get_state(org, ns, "scip_commit_go") == c["2"]
    assert await repo.scip_row_commits(org, ns, [GO_A]) == {GO_A: {c["1"], c["2"]}}
    at = c["4" if indexed == "past-it" else "2"]
    manifest = {"a/go.mod": _git(root, "rev-parse", f"{at}:a/go.mod")}
    if indexed != "after-b":
        _fast_tier_writes(ch_client, org, ns, ["a/go.mod"], _ago(120), at, manifest)
    await _upload(repo, org, ns, c["2"], GO_B)
    await _apply_uploads(org, monkeypatch, _ago(90))
    assert await repo.get_state(org, ns, "scip_commit_go") == c["2"]
    if indexed == "past-it":
        assert await repo.scip_stale_marks(org, ns, "go") == {GO_A}
        return
    assert await repo.scip_stale_marks(org, ns, "go") == set()
    if indexed == "after-b":
        _fast_tier_writes(ch_client, org, ns, ["a/go.mod"], _ago(75), at, manifest)
    at_3 = {GO_B: _git(root, "rev-parse", f"{c['3']}:{GO_B}")}
    _fast_tier_writes(ch_client, org, ns, [GO_B], _ago(60), c["3"], at_3)
    await _upload(repo, org, ns, c["3"], GO_B)
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert await repo.get_state(org, ns, "scip_commit_go") == c["3"]
    assert await repo.scip_stale_marks(org, ns, "go") == set()
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == set()


@pytest.mark.asyncio
async def test_a_symbol_a_later_build_left_does_not_date_a_file_an_older_one_wrote_last(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`2` changes `a/go.mod` and `3` puts it back, and `s` leaves the branch at `1`. `a`'s
    batch of `3` applies, `b`'s of `s` takes the watermark off the branch, and `a`'s of `2`
    then writes `a/x.go` over `3`'s build: one symbol moves, and the one it finds as it is
    keeps `3`'s commit. The rows' newest is `2`'s, which read the `go.mod` `3` does not
    hold, so `b`'s batch of `3` marks `a/x.go`, though a row of it names `3`."""
    root = tmp_path / "mirror"
    go_mod = "module example.com/a\n\ngo 1.22\n"
    seed = {"a/go.mod": go_mod, GO_A: "package a\n"}
    seed |= {"b/go.mod": "module example.com/b\n", GO_B: "package b\n"}
    bump = go_mod + "\nrequire example.com/dep v1.2.0\n"
    c = _commits(root, [("1", seed), ("2", {"a/go.mod": bump}), ("3", {"a/go.mod": go_mod})])
    _git(root, "checkout", "-q", "-b", "side", c["1"])
    _git(root, "commit", "-q", "--allow-empty", "-m", "s")
    c["s"] = _git(root, "rev-parse", "HEAD")
    org, ns = unique_org("scip-go-mod-older"), "code-go-mod-older"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = ["a/go.mod", GO_A, "b/go.mod", GO_B]
    blobs = {p: _git(root, "rev-parse", f"{c['1']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(200), c["1"], blobs)
    for commit, paths_of, files, ago in (
        ("3", (), [_two_symbols(GO_A, 5)], 180),
        ("s", (GO_B,), [], 150),
        ("2", (), [_two_symbols(GO_A, 4)], 120),
    ):
        await _upload(repo, org, ns, c[commit], *paths_of, files=files)
        await _apply_uploads(org, monkeypatch, _ago(ago))
        assert await repo.get_state(org, ns, "scip_commit_go") == c[commit]
    assert await repo.scip_row_commits(org, ns, [GO_A]) == {GO_A: {c["2"], c["3"]}}
    await _upload(repo, org, ns, c["3"], GO_B)
    await _apply_uploads(org, monkeypatch, _ago(90))
    assert await repo.get_state(org, ns, "scip_commit_go") == c["3"]
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == {GO_A}


@pytest.mark.asyncio
async def test_a_go_upload_retires_the_files_a_removed_module_leaves_in_no_module(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both modules uploaded at `1`, and no root module; at `2` the branch removes `a`'s
    `go.mod`, leaving `a/x.go` as it was, and changes `b/y.go`. The producer's run at `2`
    builds `b` alone, and uploads before it the batch that deletes the Go files no module
    holds (`run_go_monorepo_delta.sh`): the time filter reads no change of `a/x.go`, and
    its rows, `a`'s build, are retired, as the native worker retires them, where they
    would have read as current. The batches apply in one pass, in either order."""
    org, ns = unique_org("scip-go-upload-gone"), "code-go-upload-gone"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B], _ago(180))
    await _upload(repo, org, ns, C1, GO_A)
    await _upload(repo, org, ns, C1, GO_B)
    await _apply_uploads(org, monkeypatch, _ago(120))
    _fast_tier_writes(ch_client, org, ns, [GO_B], _ago(60))
    await _upload(repo, org, ns, C2, deleted=[GO_A])
    await _upload(repo, org, ns, C2, GO_B)
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert await repo.get_state(org, ns, "scip_commit_go") == C2
    assert await repo.scip_rowed_paths(org, ns, [GO_A, GO_B]) == {GO_B}
    assert await repo.scip_stale_paths(org, ns, [GO_B]) == set()
    assert await repo.scip_stale_marks(org, ns, "go") == set()


@pytest.mark.asyncio
async def test_a_go_upload_of_every_module_leaves_no_file_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The module batches of one upload apply in one pass, in either order: each marks the
    changed file of the other while its batch has not applied, and that batch ends it."""
    org, ns = unique_org("scip-go-upload-all"), "code-go-upload-all"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B], _ago(180))
    await _upload(repo, org, ns, C1, GO_A)
    await _upload(repo, org, ns, C1, GO_B)
    await _apply_uploads(org, monkeypatch, _ago(120))
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B], _ago(60))
    await _upload(repo, org, ns, C2, GO_B)
    await _upload(repo, org, ns, C2, GO_A)
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert await repo.get_state(org, ns, "scip_commit_go") == C2
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == set()
    assert await repo.scip_stale_marks(org, ns, "go") == set()


@pytest.mark.asyncio
async def test_a_go_file_the_fast_tier_writes_while_a_batch_applies_reads_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`b`'s batch reads in its fence which files to mark while `a` is current, and `a`'s
    row, stamped after that, lands before the batch moves the watermark: `a` reads stale,
    as the watermark holds only to the second before the fence."""
    org, ns = unique_org("scip-go-upload-race"), "code-go-upload-race"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B], _ago(180))
    await _upload(repo, org, ns, C1, GO_A)
    await _upload(repo, org, ns, C1, GO_B)
    await _apply_uploads(org, monkeypatch, _ago(120))
    _fast_tier_writes(ch_client, org, ns, [GO_B], _ago(60))
    await _upload(repo, org, ns, C2, GO_B)
    read = CodeRepo.paths_written_after
    reads: list[None] = []

    async def then_a_changes(self: CodeRepo, *args: Any, **kw: Any) -> list[str]:
        written = await read(self, *args, **kw)
        reads.append(None)
        if len(reads) == 2:  # the read in the fence
            _fast_tier_writes(ch_client, org, ns, [GO_A], _ago(0))
        return written

    with monkeypatch.context() as patch:
        patch.setattr(CodeRepo, "paths_written_after", then_a_changes)
        await _apply_uploads(org, monkeypatch, None)
    assert await repo.get_state(org, ns, "scip_commit_go") == C2
    assert await repo.scip_stale_marks(org, ns, "go") == set()
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == {GO_A}


async def _a_changes_after_b_uploads(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, org: str, ns: str
) -> tuple[CodeRepo, dict[str, Any]]:
    """Both modules uploaded at `1`; at `2` `b` changes and uploads, and the fast tier
    builds the row of `a`'s change a minute before `b`'s batch applies, as a round builds
    its rows long before it inserts them. Returns that row, not inserted yet."""
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B], _ago(180))
    await _upload(repo, org, ns, C1, GO_A)
    await _upload(repo, org, ns, C1, GO_B)
    with monkeypatch.context() as clock:  # `1`'s rows as old as its move, past the margin
        at = int(_ago(120).replace(tzinfo=UTC).timestamp()) * 1_000_000_000
        clock.setattr(rows_module, "version_now", lambda: at)
        await _apply_uploads(org, monkeypatch, _ago(120))
    _fast_tier_writes(ch_client, org, ns, [GO_B], _ago(60))
    await _upload(repo, org, ns, C2, GO_B)
    return repo, build_row("code_files", org=org, namespace=ns, path=GO_A, created_at=_ago(1))


async def _reads_after_its_insert(repo: CodeRepo, org: str, ns: str) -> None:
    """`a`'s row reads newer than the watermark `b`'s batch moved, so `a` reads stale."""
    assert await repo.get_state(org, ns, "scip_commit_go") == C2
    assert await repo.scip_stale_marks(org, ns, "go") == set()
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == {GO_A}


@pytest.mark.asyncio
async def test_a_go_file_row_built_before_a_batch_and_inserted_after_it_reads_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("scip-go-upload-late"), "code-go-upload-late"
    repo, row = await _a_changes_after_b_uploads(ch_client, monkeypatch, org, ns)
    await _apply_uploads(org, monkeypatch, None)
    before = _ago(0)
    await repo.insert_rows("code_files", [row])  # the round's insert lands after the batch
    await _reads_after_its_insert(repo, org, ns)
    # the row as the fast tier built it, stamped when it was inserted
    stored = ch_client.query(
        "SELECT * FROM loom.code_files FINAL WHERE org = {o:String} AND namespace = {n:String}"
        " AND path = {p:String}",
        parameters={"o": org, "n": ns, "p": GO_A},
    ).named_results()
    [got] = [{k: _plain(v) for k, v in r.items()} for r in stored]
    assert got.pop("created_at") >= before
    assert got == {k: _plain(v) for k, v in row.items() if k != "created_at"}


def _plain(value: Any) -> Any:
    """A stored value as the builder spelled it: FixedString without its padding, and a
    datetime in naive UTC."""
    if isinstance(value, bytes):
        return value.decode().rstrip("\x00")
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


@pytest.mark.asyncio
async def test_a_go_file_row_insert_waits_for_the_batch_that_holds_its_fence(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fast tier inserts `a`'s row while `b`'s batch is between its marks read and its
    watermark: the insert waits for the batch's fence, then lands stamped after it."""
    org, ns = unique_org("scip-go-upload-fence"), "code-go-upload-fence"
    repo, row = await _a_changes_after_b_uploads(ch_client, monkeypatch, org, ns)
    read = CodeRepo.paths_written_after
    inside, go_on = asyncio.Event(), asyncio.Event()
    reads: list[None] = []

    async def held(self: CodeRepo, *args: Any, **kw: Any) -> list[str]:
        written = await read(self, *args, **kw)
        reads.append(None)
        if len(reads) == 2:  # the read in the fence
            inside.set()
            await go_on.wait()
        return written

    with monkeypatch.context() as patch:
        patch.setattr(CodeRepo, "paths_written_after", held)
        applying = asyncio.create_task(_apply_uploads(org, monkeypatch, None))
        await asyncio.wait_for(inside.wait(), 30)
        inserting = asyncio.create_task(repo.insert_rows("code_files", [row]))
        await asyncio.sleep(1.5)
        assert not inserting.done()
        assert await repo.scip_stale_paths(org, ns, [GO_A]) == set()  # `a`'s old row, current
        go_on.set()
        await applying
    await inserting
    await _reads_after_its_insert(repo, org, ns)


@pytest.mark.asyncio
async def test_a_go_file_row_that_lands_after_a_batchs_first_read_is_marked_in_its_fence(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batch's first read of the files to mark runs outside its fence; the fast tier
    inserts `a`'s row after that read, however long before it built the row, and so
    stamps it after the batch first gave the fence up. The read in the fence, of the
    rows stamped since, sees it, and the batch marks it."""
    org, ns = unique_org("scip-go-upload-second-read"), "code-go-upload-second-read"
    repo, row = await _a_changes_after_b_uploads(ch_client, monkeypatch, org, ns)
    row["created_at"] = _ago(10)  # built ten minutes before it is inserted
    read = CodeRepo.paths_written_after
    reads: list[list[str]] = []

    async def then_a_lands(self: CodeRepo, *args: Any, **kw: Any) -> list[str]:
        written = await read(self, *args, **kw)
        reads.append(written)
        if len(reads) == 1:
            await repo.insert_rows("code_files", [row])
        return written

    with monkeypatch.context() as patch:
        patch.setattr(CodeRepo, "paths_written_after", then_a_lands)
        await _apply_uploads(org, monkeypatch, None)
    assert reads == [[GO_B], [GO_A]]
    assert await repo.get_state(org, ns, "scip_commit_go") == C2
    assert await repo.scip_stale_marks(org, ns, "go", value=C2) == {GO_A}
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == {GO_A}


@pytest.mark.asyncio
async def test_a_go_batch_after_a_cleared_watermark_marks_the_other_modules_a_page_at_a_time(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the watermark cleared every live Go file reads stale by age: `b`'s batch reads
    them outside its fence a page at a time and marks the other modules' files, except one
    whose mark is in force, and its read in the fence returns none of them, as none was
    written since it first took the fence."""
    org, ns = unique_org("scip-go-upload-pages"), "code-go-upload-pages"
    repo = await _repo()
    others = [f"a/{i}.go" for i in range(5)]
    _fast_tier_writes(ch_client, org, ns, [*others, GO_B], _ago(180))
    files = [_go_file(p) for p in [*others, GO_B]]
    await apply_delta(repo, org, ns, ScipDelta(commit=C1, files=files), tier="go")
    await _tiers_ran(repo, org, ns, _ago(60), ["scip_commit_go"], monkeypatch, commit="")
    held = {f"scip_stale:go:{others[3]}": f"unbuilt:{C1}"}  # an earlier run's mark stands
    await repo.set_states(org, ns, held)
    await _upload(repo, org, ns, C2, GO_B)
    read = CodeRepo.paths_written_after
    reads: list[tuple[bool, list[str]]] = []

    async def recorded(self: CodeRepo, *args: Any, **kw: Any) -> list[str]:
        written = await read(self, *args, **kw)
        reads.append((kw["since"] is not None, written))
        return written

    with monkeypatch.context() as patch:
        patch.setattr(CodeRepo, "paths_written_after", recorded)
        patch.setattr(scip_apply, "MARKS_PAGE", 2)
        await _apply_uploads(org, monkeypatch, _ago(30))
    assert reads == [
        (False, others[:2]),
        (False, others[2:4]),
        (False, [others[4], GO_B]),
        (False, []),
        (True, []),
    ]
    assert await repo.scip_stale_marks(org, ns, "go", value=C2) == set(others) - {others[3]}
    assert await repo.scip_stale_marks(org, ns, "go", value=f"unbuilt:{C1}") == {others[3]}
    assert await repo.scip_stale_paths(org, ns, [*others, GO_B]) == set(others)


async def _native_build_meets_a_fast_tier_write(
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    org: str,
    ns: str,
    worker: Any,
    path: str,
    written: str,
) -> tuple[CodeRepo, Any]:
    """A namespace that runs only `worker`'s tier, built at `1`. The branch moves to `2`,
    and while the native build of `2` runs, the fast tier writes `path`'s row again,
    indexed at `written`. This host's mirror reports `2` as the branch head to every
    read; a row of a later commit comes from a fast tier whose mirror is ahead."""
    from server.code.app.index import gitrepo

    repo = await _repo()
    tier = worker.PRODUCER
    _fast_tier_writes(ch_client, org, ns, [path], _ago(180))
    await apply_delta(repo, org, ns, ScipDelta(commit=C1, files=[_go_file(path)]), tier=tier)
    await _tiers_ran(repo, org, ns, _ago(120), [worker.WATERMARK], monkeypatch, commit=C1)
    await repo.set_state(org, ns, "git_head", C2)
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=C2))
    monkeypatch.setattr(worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(worker, "git", AsyncMock())

    def build(out: Path) -> None:
        delta = {"delta_version": 1, "commit": C2, "files": [_go_file(path).model_dump()]}
        out.write_text(json.dumps(delta))
        _fast_tier_writes(ch_client, org, ns, [path], _ago(5), written)  # a 10-minute build

    if tier == "go":

        async def go_harness(
            co: Path, base: str, head: str, out: Path, modules: list[str], cfg: Any
        ):
            build(out / f"{path.split('/')[0]}.json")
            return Unmasked(f"done {path.split('/')[0]}\n".encode())

        monkeypatch.setattr(worker, "_run_harness", go_harness)
        monkeypatch.setattr(worker, "_module_dirs", AsyncMock(return_value=[path.split("/")[0]]))
        monkeypatch.setattr(worker, "_changed_paths", AsyncMock(return_value=[path]))
    else:

        async def ts_harness(co: Path, base: str, head: str, out: Path, *a: Any, **kw: Any):
            build(out)

        monkeypatch.setattr(worker, "_run_harness", ts_harness)
        monkeypatch.setattr(worker, "prepare_dependencies", AsyncMock())
        monkeypatch.setattr(worker, "_lockfile_changed", AsyncMock(return_value=False))
    cfg = repo_config(org=org, namespace=ns, scip_producer=tier, git_branch="main")
    with monkeypatch.context() as clock:
        clock.setattr(worker, "target_stamp", lambda: _ago(10))  # the pass began 10 minutes ago
        await worker._run_repo(repo, cfg, getattr(worker, _RESULTS[tier])())
    assert await repo.get_state(org, ns, worker.WATERMARK) == C2
    return repo, cfg


_RESULTS = {
    "go": "CodeScipGoDeltaResult",
    "typescript": "CodeScipTsDeltaResult",
    "python": "CodeScipPyDeltaResult",
    "clang": "CodeScipDeltaResult",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("written", [C2, C3], ids=["target", "later"])
@pytest.mark.parametrize("tier", ["go", "typescript"])
async def test_a_file_the_fast_tier_writes_while_a_native_build_runs_reads_stale_against_it(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tier: str, written: str
) -> None:
    """The build's edges for the file are those of `2`, and the row may hold a later
    commit's bytes, so the file reads stale. A pass that finds the tier current at `2`
    makes it current only if the row was indexed at `2`."""
    from server.code.workers import scip_ts_delta as ts_worker

    worker = go_worker if tier == "go" else ts_worker
    path = GO_A if tier == "go" else TS
    org, ns = unique_org(f"scip-{tier}-native"), f"code-{tier}-native"
    repo, cfg = await _native_build_meets_a_fast_tier_write(
        ch_client, monkeypatch, tmp_path, org, ns, worker, path, written
    )
    assert await repo.scip_stale_paths(org, ns, [path]) == {path}
    # the next pass finds the tier current at `2`, and stamps it with its own start
    await worker._run_repo(repo, cfg, getattr(worker, _RESULTS[tier])())
    assert await repo.scip_stale_paths(org, ns, [path]) == (set() if written == C2 else {path})


@pytest.mark.asyncio
@pytest.mark.parametrize("written", [C2, C3], ids=["target", "later"])
@pytest.mark.parametrize("tier", ["python", "clang"])
async def test_a_file_the_fast_tier_writes_after_a_build_s_move_reads_current_from_a_later_pass(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tier: str, written: str
) -> None:
    """The Python and C++ workers stamp a build's watermark when they move it, so a row the
    fast tier writes after that second reads stale by its age, also on a branch that does
    not move again. A later pass that finds the tier current at `2` moves the stamp past
    the row when it was indexed at `2`; a row of a later commit stays stale."""
    from server.code.app.index import gitrepo
    from server.code.workers import scip_delta as cpp_worker
    from server.code.workers import scip_py_delta as py_worker

    worker, path = (py_worker, PY) if tier == "python" else (cpp_worker, CPP)
    org, ns = unique_org(f"scip-{tier}-after-move"), f"code-{tier}-after-move"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [path], _ago(180))
    await apply_delta(repo, org, ns, ScipDelta(commit=C1, files=[_go_file(path)]), tier=tier)
    await _tiers_ran(repo, org, ns, _ago(120), [worker.WATERMARK], monkeypatch, commit=C1)
    await repo.set_state(org, ns, "git_head", C2)
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=C2))
    delta = {"delta_version": 1, "commit": C2, "files": [_go_file(path).model_dump()]}

    def build(out: Path) -> None:
        out.write_text(json.dumps(delta))

    if tier == "python":

        async def py_harness(co: Path, base: str, head: str, out: Path, **_: Any) -> None:
            build(out)

        monkeypatch.setattr(worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
        monkeypatch.setattr(worker, "git", AsyncMock())
        monkeypatch.setattr(worker, "_run_harness", py_harness)
    else:

        async def cpp_harness(*_: Any, out_dir: Path, **__: Any) -> tuple[int, str, Unmasked]:
            build(out_dir / "delta.json")
            return 0, "", Unmasked(b"")

        paths = (tmp_path, "scip-clang", tmp_path, None)
        monkeypatch.setattr(worker, "_resolve_paths", lambda cfg: paths)
        monkeypatch.setattr(worker, "move_checkout", AsyncMock())
        monkeypatch.setattr(worker, "run_harness", cpp_harness)
    cfg = repo_config(org=org, namespace=ns, scip_producer=tier, git_branch="main")
    await worker._run_repo(repo, cfg, getattr(worker, _RESULTS[tier])())
    assert await repo.get_state(org, ns, worker.WATERMARK) == C2
    _fast_tier_writes(ch_client, org, ns, [path], _ago(-1), written)  # after the move's stamp
    assert await repo.scip_stale_paths(org, ns, [path]) == {path}
    with monkeypatch.context() as clock:
        clock.setattr(worker, "target_stamp", lambda: _ago(-2))  # a later pass's start
        await worker._run_repo(repo, cfg, getattr(worker, _RESULTS[tier])())
    assert await repo.get_state(org, ns, worker.WATERMARK) == C2
    assert await repo.scip_stale_paths(org, ns, [path]) == (set() if written == C2 else {path})


async def _publish_batch(
    repo: CodeRepo,
    org: str,
    ns: str,
    monkeypatch: pytest.MonkeyPatch,
    batch: str,
    commit: str,
    *,
    build: str,
    producer: str,
) -> None:
    """The batch staged as `batch` publishes: this build's `code_scip_apply` applies it, or
    the previous build's records it applied and then moves its watermark as it does, a
    write at the key's next version (`next_version`, which this build's `set_state` writes
    one past) with no fence and the write's own stamp."""
    if build == "this":
        await _apply_uploads(org, monkeypatch, None)
        return
    await repo.upsert_scip_batch(
        org, ns, batch, commit_sha=commit, total_parts=1, status="applied", producer=producer
    )
    watermark = scip_apply.watermark_key_for(producer)
    key = {"org": org, "namespace": ns, "state_key": watermark}
    version = await next_version(get_client(), "loom.code_index_state", key)
    await store_base.CodeRepoBase.set_state(  # `past` one below: the row lands at `version`
        repo, org, ns, watermark, commit, str(uuid.UUID(batch)), past=version - 1
    )


def _moved_batch(detail: str) -> str:
    """The batch a watermark's detail names: this build's move writes it with its parts'
    digest (`moved_detail`), the previous build's the ID alone."""
    return moved_detail_of(detail)[0] or detail


# Who publishes the batch that meets a native pass's write, and whether the watermark row
# that pass read is ahead of ClickHouse's clock, so the batch's write takes the version
# floor (`_ahead_of_the_clock`). The previous build's floor is the row's version plus one,
# the one the pass writes too (rolling-upgrades rule 1512).
_PUBLISHERS = pytest.mark.parametrize(
    ("build", "floor"),
    [("this", False), ("previous", False), ("this", True)],
    ids=["this-build", "previous-build", "this-build-at-the-floor"],
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("build", "floor", "at"),
    [(b, False, at) for b in ("this", "previous") for at in ("reads", "write")]
    + [(b, True, "write") for b in ("this", "previous")],
    ids=[
        f"{b}-build-{at}"
        for b in ("this", "previous")
        for at in ("during-its-reads", "at-its-write")
    ]
    + [f"{b}-build-at-the-floor" for b in ("this", "previous")],
)
@pytest.mark.parametrize(
    ("tier", "commit"), [("go", C2), ("typescript", C3)], ids=["go-at-target", "ts-later"]
)
async def test_a_batch_that_publishes_while_a_pass_restamps_the_watermark_keeps_it(
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    tier: str,
    commit: str,
    build: str,
    floor: bool,
    at: str,
) -> None:
    """A pass finds its tier current at `2` and moves the watermark's stamp forward
    (`restamp_current`) while an uploaded batch, a Go batch of module `b` at `2` or a
    TypeScript batch at `3`, publishes: after the restamp's first read of the rows, or
    between its last read and its write, through this build's `code_scip_apply` or the
    previous build's, which marks the batch applied, so the restamp finds none waiting,
    and then writes the watermark with no fence. The batch's watermark stands, its batch
    id with it: a Go watermark a batch wrote vouches only for the modules it holds, so the
    next native pass runs every module, and the TypeScript batch's edges are those of `3`.
    On a row ahead of ClickHouse's clock the previous build's batch would take the version
    the restamp writes, and the restamp's insert could land last, so the restamp leaves
    the stamp as it is, whichever build publishes, and the batch publishes after it."""
    from server.code.app.index.compiler_tier import restamp_current
    from server.code.workers import scip_ts_delta as ts_worker

    worker = go_worker if tier == "go" else ts_worker
    path = GO_B if tier == "go" else TS
    org, ns = unique_org(f"scip-{tier}-restamp-publish"), f"code-{tier}-restamp-publish"
    repo = await _repo()
    ran = _ago(120)
    await _tiers_ran(repo, org, ns, ran, [worker.WATERMARK], monkeypatch, commit=C2)
    if floor:
        _ahead_of_the_clock(ch_client, org, ns, worker.WATERMARK)
    _fast_tier_writes(ch_client, org, ns, [path], _ago(60), C2)  # the restamp moves past it
    cfg = repo_config(org=org, namespace=ns, scip_producer=tier)
    read, write = CodeRepo.paths_written_after, CodeRepo.set_state
    published: list[str] = []
    batch = ""

    async def publish(where: str) -> None:
        # uploaded after the restamp found no batch waiting (`pending_scip_producers`)
        nonlocal batch
        published.append(where)
        batch = await _upload(repo, org, ns, commit, path, producer=tier)
        await _publish_batch(repo, org, ns, monkeypatch, batch, commit, build=build, producer=tier)

    async def scan(self: CodeRepo, *args: Any, **kw: Any) -> list[str]:
        written = await read(self, *args, **kw)
        if at == "reads" and not published:
            await publish("reads")
        return written

    async def restamp_write(self: CodeRepo, o: str, n: str, key: str, *args: Any, **kw: Any) -> Any:
        if at == "write" and key == worker.WATERMARK and not published:
            await publish("write")
        return await write(self, o, n, key, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(CodeRepo, "paths_written_after", scan)
        patch.setattr(CodeRepo, "set_state", restamp_write)
        await restamp_current(repo, cfg, tier, worker.WATERMARK, C2, _ago(10))
    assert published == ([] if floor else [at])
    if floor:
        held = await repo.get_state_entry(org, ns, worker.WATERMARK)
        assert held is not None and held["updated_at"] == ran
        await publish("after")
    got = await repo.get_state_entry(org, ns, worker.WATERMARK)
    assert got is not None
    assert (got["value"], _moved_batch(got["detail"])) == (commit, str(uuid.UUID(batch)))


@pytest.mark.asyncio
@_PUBLISHERS
@pytest.mark.parametrize("tier", ["go", "typescript", "python"])
async def test_a_batch_that_publishes_while_a_native_pass_builds_keeps_the_watermark(
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tier: str,
    build: str,
    floor: bool,
) -> None:
    """A native pass reads the watermark at `1` and builds `2`, and while it builds an
    uploaded batch of `3` publishes, through this build's `code_scip_apply` or the
    previous build's. The pass's move lands one version past the watermark it read, and
    the batch's past that, also when it took the version floor, so the batch's watermark
    stands, its batch id with it: the next Go pass runs every module from it, and the
    next TypeScript or Python pass builds from `3`."""
    from server.code.app.index import gitrepo
    from server.code.workers import scip_py_delta as py_worker
    from server.code.workers import scip_ts_delta as ts_worker

    worker = {"go": go_worker, "typescript": ts_worker, "python": py_worker}[tier]
    path, other = {"go": (GO_A, GO_B), "typescript": (TS, "web/other.ts")}.get(
        tier, (PY, "lib/other.py")
    )
    org, ns = unique_org(f"scip-{tier}-build-publish"), f"code-{tier}-build-publish"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [path, other], _ago(180), C1)
    delta = ScipDelta(commit=C1, files=[_go_file(path), _go_file(other)])
    await apply_delta(repo, org, ns, delta, tier=tier)
    await _tiers_ran(repo, org, ns, _ago(120), [worker.WATERMARK], monkeypatch, commit=C1)
    if floor:
        _ahead_of_the_clock(ch_client, org, ns, worker.WATERMARK)
    await repo.set_state(org, ns, "git_head", C2)
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=C2))
    monkeypatch.setattr(worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(worker, "git", AsyncMock())
    batch = await _upload(repo, org, ns, C3, other, producer=tier)

    async def build_meets_a_batch(out: Path) -> None:
        delta = {"delta_version": 1, "commit": C2, "files": [_go_file(path).model_dump()]}
        await asyncio.to_thread(out.write_text, json.dumps(delta))
        await _publish_batch(repo, org, ns, monkeypatch, batch, C3, build=build, producer=tier)

    if tier == "go":

        async def go_harness(
            co: Path, base: str, head: str, out: Path, modules: list[str], cfg: Any
        ) -> Unmasked:
            await build_meets_a_batch(out / "a.json")
            return Unmasked(b"done a\n")

        monkeypatch.setattr(worker, "_run_harness", go_harness)
        monkeypatch.setattr(worker, "_module_dirs", AsyncMock(return_value=["a", "b"]))
        monkeypatch.setattr(worker, "_changed_paths", AsyncMock(return_value=[path]))
    else:

        async def harness(co: Path, base: str, head: str, out: Path, *a: Any, **kw: Any):
            await build_meets_a_batch(out)

        monkeypatch.setattr(worker, "_run_harness", harness)
    if tier == "typescript":
        monkeypatch.setattr(worker, "prepare_dependencies", AsyncMock())
        monkeypatch.setattr(worker, "_lockfile_changed", AsyncMock(return_value=False))
    cfg = repo_config(org=org, namespace=ns, scip_producer=tier, git_branch="main")
    with monkeypatch.context() as clock:
        if tier != "python":  # the Python worker stamps its move as it writes it
            clock.setattr(worker, "target_stamp", lambda: _ago(10))
        await worker._run_repo(repo, cfg, getattr(worker, _RESULTS[tier])())
    got = await repo.get_state_entry(org, ns, worker.WATERMARK)
    assert got is not None
    assert (got["value"], _moved_batch(got["detail"])) == (C3, str(uuid.UUID(batch)))


@pytest.mark.asyncio
async def test_a_go_pass_that_clears_its_watermark_for_a_module_failure_moves_it_past_the_clear(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The tier's record fails on a module no retry key names, so the pass clears the
    watermark it read at `1` and runs every module at `2`. Its move lands past the clear,
    the pass's own write, not past the row it read first, which the clear outranks."""
    from server.code.app.index import gitrepo
    from server.code.domain.index import tier_health

    org, ns = unique_org("scip-go-clear"), "code-go-clear"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [GO_A], _ago(180), C1)
    await apply_delta(repo, org, ns, ScipDelta(commit=C1, files=[_go_file(GO_A)]), tier="go")
    await _tiers_ran(repo, org, ns, _ago(120), [go_worker.WATERMARK], monkeypatch, commit=C1)
    record = tier_health.failed(None, "go", "TierDegraded: a: scip-go failed:", _ago(60))
    await repo.set_state(org, ns, tier_health.state_key("go"), record.to_json())
    await repo.set_state(org, ns, "git_head", C2)
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=C2))
    monkeypatch.setattr(go_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(go_worker, "git", AsyncMock())
    builds: list[str] = []

    async def go_harness(
        co: Path, base: str, head: str, out: Path, modules: list[str], cfg: Any
    ) -> Unmasked:
        builds.append(base)
        delta = {"delta_version": 1, "commit": head, "files": [_go_file(GO_A).model_dump()]}
        await asyncio.to_thread((out / "a.json").write_text, json.dumps(delta))
        return Unmasked(b"done a\n")

    monkeypatch.setattr(go_worker, "_run_harness", go_harness)
    monkeypatch.setattr(go_worker, "_module_dirs", AsyncMock(return_value=["a"]))
    monkeypatch.setattr(go_worker, "_changed_paths", AsyncMock(return_value=[]))
    cfg = repo_config(org=org, namespace=ns, scip_producer="go", git_branch="main")
    with monkeypatch.context() as clock:
        clock.setattr(go_worker, "target_stamp", lambda: _ago(10))
        await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())
    assert builds == ["--full"]
    got = await repo.get_state_entry(org, ns, go_worker.WATERMARK)
    assert got is not None and (got["value"], got["detail"]) == (C2, "")


@pytest.mark.asyncio
@pytest.mark.parametrize("written", [150, 60], ids=["before-the-last-move", "after-it"])
@pytest.mark.parametrize("tier", ["go", "typescript"])
async def test_a_file_a_batch_lists_stays_stale_when_no_mirror_here_ties_its_later_row(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tier: str, written: int
) -> None:
    """The entry is mirrored, but not on the host that applies the batches. The fast tier
    wrote `path` at `3`, from a host whose mirror is ahead, before or after a batch of `1`
    moved the watermark, and `same` at `2` after it; `old` still holds its row of `1`. A
    batch of `2` lists all three. Nothing here can read `3` or `1` against `2`, so `path`
    reads stale, marked at `2` by the batch's apply (a row older than the watermark) or
    its move, and so does `old`, whose bytes `2` may have changed: a later move on a host
    whose mirror holds `2` ends that mark. `same`, indexed at the batch's commit, reads
    current."""
    path, same, old = (GO_A, GO_B, "c/z.go") if tier == "go" else (TS, "web/b.ts", "web/c.ts")
    org, ns = unique_org(f"scip-{tier}-no-mirror"), f"code-{tier}-no-mirror"
    _entry(monkeypatch, org, ns, str(tmp_path / "no-mirror-here"))
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [path, same, old], _ago(180), C1)
    if written == 150:
        _fast_tier_writes(ch_client, org, ns, [path], _ago(written), C3)
    await _upload(repo, org, ns, C1, path, same, old, producer=tier)
    await _apply_uploads(org, monkeypatch, _ago(120))
    if written == 60:
        _fast_tier_writes(ch_client, org, ns, [path], _ago(written), C3)
    _fast_tier_writes(ch_client, org, ns, [same], _ago(60), C2)
    await _upload(repo, org, ns, C2, path, same, old, producer=tier)
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert await repo.get_state(org, ns, scip_apply.watermark_key_for(tier)) == C2
    assert await repo.scip_stale_paths(org, ns, [path, same, old]) == {path, old}
    assert await repo.scip_stale_marks(org, ns, tier, value=f"revision:{C2}") == {path, old}


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["go", "typescript"])
async def test_a_late_batch_where_no_mirror_holds_its_commit_leaves_a_tied_row_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tier: str
) -> None:
    """A batch of `2` tied `path`'s row, indexed at `2`, to its commit when it moved the
    watermark. A delayed batch of `1` lists the file and applies on a host that cannot
    read `1` in the entry's mirror: the row, older than the watermark, is its apply's to
    check, and nothing there ties it to `1`, so the file reads stale, marked at `1`,
    instead of current with the edges of `1`."""
    path = GO_A if tier == "go" else TS
    org, ns = unique_org(f"scip-{tier}-late-no-mirror"), f"code-{tier}-late-no-mirror"
    _entry(monkeypatch, org, ns, str(tmp_path / "no-mirror-here"))
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [path], _ago(180), C2)
    await _upload(repo, org, ns, C2, path, producer=tier)
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert await repo.scip_stale_paths(org, ns, [path]) == set()
    await _upload(repo, org, ns, C1, path, producer=tier)  # the late batch
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert await repo.get_state(org, ns, scip_apply.watermark_key_for(tier)) == C1
    assert await repo.scip_stale_paths(org, ns, [path]) == {path}
    assert await repo.scip_stale_marks(org, ns, tier, value=f"revision:{C1}") == {path}


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["none", "external"])
@pytest.mark.parametrize("tier", ["go", "typescript"])
async def test_a_batch_on_an_entry_no_host_mirrors_reads_its_rows_by_their_age(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tier: str, entry: str
) -> None:
    """No configured entry holds the namespace, or another Loom instance indexes it, so no
    host here mirrors it and nothing can tie a row to a commit: the rows read by their
    age, and the batch marks none of them."""
    path = GO_A if tier == "go" else TS
    org, ns = unique_org(f"scip-{tier}-unmirrored"), f"code-{tier}-unmirrored"
    if entry == "external":
        _entry(monkeypatch, org, ns, str(tmp_path / "no-mirror-here"), indexer="external")
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [path], _ago(180), C1)
    await _upload(repo, org, ns, C2, path, producer=tier)
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert await repo.scip_stale_paths(org, ns, [path]) == set()
    assert await repo.scip_stale_marks(org, ns, tier) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("head", [C2, C3], ids=["current", "moved"])
async def test_a_native_pass_after_an_upload_s_batch_indexes_every_module(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, head: str
) -> None:
    """An entry fed by the native Go worker and by uploads. The native worker built `1`;
    an upload's batch of `2` that holds only module B moves the watermark, and the fast
    tier then writes module A's changed file at `2`, whose edges are still those of `1`.
    The next native pass, at `2` or at `3` with no change to A, does not restamp the
    batch's watermark or run from its commit: it indexes every module, as a first run."""
    from server.code.app.index import gitrepo

    org, ns = unique_org("scip-go-native-upload"), "code-go-native-upload"
    repo = await _repo()
    gone = "b/gone.go"  # deleted at `3`: the full run still retires its rows
    _fast_tier_writes(ch_client, org, ns, [GO_A, gone], _ago(180), C1)
    delta = ScipDelta(commit=C1, files=[_go_file(GO_A), _go_file(gone)])
    await apply_delta(repo, org, ns, delta, tier="go")
    await _tiers_ran(repo, org, ns, _ago(120), [go_worker.WATERMARK], monkeypatch, commit=C1)
    await repo.set_state(org, ns, "git_head", head)
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=head))
    await repo.set_state(org, ns, go_worker.WATERMARK, C2, detail="batch-b", updated_at=_ago(4))
    _fast_tier_writes(ch_client, org, ns, [GO_A], _ago(3), C2)
    assert await repo.scip_stale_paths(org, ns, [GO_A]) == {GO_A}
    builds: list[tuple[str, list[str]]] = []

    async def go_harness(
        co: Path, base: str, target: str, out: Path, modules: list[str], cfg: Any
    ) -> Unmasked:
        builds.append((base, modules))
        for path in (GO_A, GO_B):
            # a full index holds every file of its module's tree: `gone` until `3`
            held = [path, gone] if path == GO_B and target == C2 else [path]
            files = [_go_file(p).model_dump() for p in held]
            delta = {"delta_version": 1, "commit": target, "files": files}
            (out / f"{path.split('/')[0]}.json").write_text(json.dumps(delta))
        return Unmasked(b"done a\ndone b\n")

    monkeypatch.setattr(go_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(go_worker, "git", AsyncMock())
    monkeypatch.setattr(go_worker, "_run_harness", go_harness)
    monkeypatch.setattr(go_worker, "_module_dirs", AsyncMock(return_value=["a", "b"]))
    monkeypatch.setattr(go_worker, "_changed_paths", AsyncMock(return_value=[gone]))
    cfg = repo_config(org=org, namespace=ns, scip_producer="go", git_branch="main")
    await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())
    assert builds == [("--full", [])]
    assert await repo.scip_stale_paths(org, ns, [GO_A]) == set()
    live = await repo.live_scip_paths(org, ns)
    assert gone not in live if head == C3 else gone in live
    entry = await repo.get_state_entry(org, ns, go_worker.WATERMARK)
    assert entry is not None and (entry["value"], entry["detail"]) == (head, "")


def _git(root: Path, *args: str) -> str:
    import subprocess

    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _history(
    tmp_path: Path,
    paths: list[str],
    *,
    ahead: bool = True,
    changes: tuple[str, ...] = ("a", "b"),
    reverted: bool = False,
    forked: bool = False,
) -> tuple[str, dict, dict]:
    """A mirror whose `main` runs `base`, `a`, `b` (and `c` when `reverted`, which puts
    back `a`'s bytes), changing `paths[0]` at each commit `changes` names; the other paths
    keep their bytes from `base` on. Without `ahead` the mirror ends at `a`: `b` came from
    a fast tier whose mirror is ahead of this one. With `forked`, `a` is on a branch of its
    own off `base`, as a push that replaced it leaves it, and `main` runs `base`, `b`: a
    batch of `a` that applies after a build of `b` is not late (`watermark_past`).
    Returns the git dir, the commits by name, and each path's blob at each commit."""
    root = tmp_path / "mirror"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    commits: dict[str, str] = {}
    text = "base"
    for name in ("base", "a", "b", *(["c"] if reverted else [])):
        if forked and name == "a":
            _git(root, "checkout", "-q", "-b", "replaced")
        if forked and name == "b":
            _git(root, "checkout", "-q", "main")
            text = "base"
        text = name if name in changes else "a" if name == "c" else text
        for i, path in enumerate(paths):
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(f"// {text if i == 0 else 'same'}\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "--allow-empty", "-m", name)
        commits[name] = _git(root, "rev-parse", "HEAD")
    blobs = {
        name: {path: _git(root, "rev-parse", f"{sha}:{path}") for path in paths}
        for name, sha in commits.items()
    }
    if not ahead:
        _git(root, "reset", "-q", "--hard", commits["a"])
        _git(root, "reflog", "expire", "--expire=now", "--all")
        _git(root, "gc", "-q", "--prune=now")
    return str(root / ".git"), commits, blobs


def _entry(monkeypatch: pytest.MonkeyPatch, org: str, ns: str, git_dir: str, **kw: Any) -> Any:
    cfg = repo_config(org=org, namespace=ns, git_dir=git_dir, git_branch="main", **kw)
    monkeypatch.setattr(
        "server.code.domain.index.repos.repo_for_namespace",
        lambda o, n: cfg if (o, n) == (org, ns) else None,
    )
    return cfg


@pytest.mark.asyncio
@pytest.mark.parametrize("built_later", [False, True], ids=["row-newer", "after-a-later-build"])
async def test_a_late_go_batch_of_an_older_commit_leaves_its_later_row_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, built_later: bool
) -> None:
    """The fast tier indexed `GO_A` at `b` before the producer's batch of `a` published:
    the batch's edges for it are `a`'s, so it reads stale, whether its row is newer than
    the watermark the batch found or older (a build of `b` applied it first, finding the
    rows of `base` unchanged), until a build of `b` applies it again. `GO_B`, rewritten at
    `b` with the bytes `a` holds, reads current."""
    git_dir, c, blobs = _history(tmp_path, [GO_A, GO_B])
    org, ns = unique_org("scip-go-late"), "code-go-late"
    _entry(monkeypatch, org, ns, git_dir)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B], _ago(180), c["base"], blobs["base"])
    await _upload(repo, org, ns, c["base"], GO_A, GO_B)
    await _apply_uploads(org, monkeypatch, _ago(120))
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B], _ago(60), c["b"], blobs["b"])
    if built_later:
        await _upload(repo, org, ns, c["b"], GO_A, GO_B)
        await _apply_uploads(org, monkeypatch, _ago(50))
        assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == set()
    await _upload(repo, org, ns, c["a"], GO_A, GO_B)  # the late batch
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert await repo.get_state(org, ns, "scip_commit_go") == c["a"]
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == {GO_A}
    assert await repo.scip_stale_marks(org, ns, "go", value=f"revision:{c['a']}") == {GO_A}
    await _upload(repo, org, ns, c["b"], GO_A, GO_B)
    await _apply_uploads(org, monkeypatch, _ago(20))
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == set()
    assert await repo.scip_stale_marks(org, ns, "go") == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["go", "typescript"])
async def test_a_restamp_between_a_batch_s_apply_and_its_move_leaves_the_rows_between_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tier: str
) -> None:
    """A native pass built `b`, and the fast tier then wrote `path` again at `b`. A delayed
    batch of `a`, which `b` does not follow (`_history`'s `forked`), lists the file, and its
    apply ties only the rows no newer than the watermark it read: this row is newer. Before
    the batch moves the watermark, a pass that finds the tier current at `b` moves the stamp
    past the row (`restamp_current`). That pass read the waiting batches before this one was
    uploaded (`pending_scip_producers`). The move reads the rows from the stamp the batch
    read before its apply, so the row, indexed past `a` with other bytes, reads stale,
    marked at `a`, instead of current with the edges of `a`."""
    from server.code.app.index.compiler_tier import restamp_current

    key = scip_apply.watermark_key_for(tier)
    path = GO_A if tier == "go" else TS
    git_dir, c, blobs = _history(tmp_path, [path, "README.md"], forked=True)
    org, ns = unique_org(f"scip-{tier}-restamp-gap"), f"code-{tier}-restamp-gap"
    cfg = _entry(monkeypatch, org, ns, git_dir, scip_producer=tier)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [path], _ago(180), c["b"], blobs["b"])
    await apply_delta(repo, org, ns, ScipDelta(commit=c["b"], files=[_go_file(path)]), tier=tier)
    await _tiers_ran(repo, org, ns, _ago(120), [key], monkeypatch, commit=c["b"])
    _fast_tier_writes(ch_client, org, ns, [path], _ago(60), c["b"], blobs["b"])
    await _upload(repo, org, ns, c["a"], path, producer=tier)  # the late batch
    publish, stamp = scip_apply._publish, _ago(10)

    async def restamped_first(*args: Any, **kw: Any) -> bool:
        # its read of the waiting batches ran before this one was uploaded
        with monkeypatch.context() as patch:
            patch.setattr(repo, "pending_scip_producers", AsyncMock(return_value=set()))
            await restamp_current(repo, cfg, tier, key, c["b"], stamp)
        entry = await repo.get_state_entry(org, ns, key)
        assert entry is not None and (entry["value"], entry["updated_at"]) == (c["b"], stamp)
        return await publish(*args, **kw)

    monkeypatch.setattr(scip_apply, "_publish", restamped_first)
    await _apply_uploads(org, monkeypatch, None)
    assert await repo.get_state(org, ns, key) == c["a"]
    assert await repo.scip_stale_paths(org, ns, [path]) == {path}
    assert await repo.scip_stale_marks(org, ns, tier, value=f"revision:{c['a']}") == {path}


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["rounds", "waiting"])
@pytest.mark.parametrize("tier", ["go", "typescript"])
async def test_a_restamp_while_a_batch_applies_or_waits_leaves_the_rows_it_passes_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tier: str, when: str
) -> None:
    """As above, but the delayed batch then waits for its move (`_publish` finds the fence
    held), so the watermark stays at `b` with the edges of `a` applied. A pass that read
    the waiting batches before this one was uploaded moves the stamp past the row while
    the batch's rounds run: the apply ties the rows up to the stamp it finds after them,
    so the row, past `a` with other bytes, reads stale, marked at `a`. A pass that finds
    the batch waiting leaves the stamp as it is (`pending_scip_producers`), and the row
    reads stale by its age."""
    from server.code.app.index import scip_delta
    from server.code.app.index.compiler_tier import restamp_current

    key = scip_apply.watermark_key_for(tier)
    path = GO_A if tier == "go" else TS
    git_dir, c, blobs = _history(tmp_path, [path, "README.md"], forked=True)
    org, ns = unique_org(f"scip-{tier}-restamp-held"), f"code-{tier}-restamp-held"
    cfg = _entry(monkeypatch, org, ns, git_dir, scip_producer=tier)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [path], _ago(180), c["b"], blobs["b"])
    await apply_delta(repo, org, ns, ScipDelta(commit=c["b"], files=[_go_file(path)]), tier=tier)
    ran, stamp = _ago(120), _ago(10)
    await _tiers_ran(repo, org, ns, ran, [key], monkeypatch, commit=c["b"])
    _fast_tier_writes(ch_client, org, ns, [path], _ago(60), c["b"], blobs["b"])
    batch = await _upload(repo, org, ns, c["a"], path, producer=tier)
    apply_files = scip_delta._apply_files

    async def restamp(*, seen: bool) -> None:
        with monkeypatch.context() as patch:
            if not seen:
                patch.setattr(repo, "pending_scip_producers", AsyncMock(return_value=set()))
            await restamp_current(repo, cfg, tier, key, c["b"], stamp)

    async def then_restamped(*args: Any, **kw: Any) -> None:
        await apply_files(*args, **kw)
        await restamp(seen=False)

    async def waits(*args: Any, **kw: Any) -> bool:
        await restamp(seen=True)
        return False

    with monkeypatch.context() as patch:
        if when == "rounds":
            patch.setattr(scip_delta, "_apply_files", then_restamped)
        patch.setattr(
            scip_apply, "_publish", waits if when == "waiting" else AsyncMock(return_value=False)
        )
        try:
            await _apply_uploads(org, monkeypatch, None)
        finally:  # no later pass of another test applies the batch left pending
            await repo.upsert_scip_batch(
                org, ns, batch, commit_sha=c["a"], total_parts=1, status="failed", producer=tier
            )
    entry = await repo.get_state_entry(org, ns, key)
    moved = stamp if when == "rounds" else ran
    assert entry is not None and (entry["value"], entry["updated_at"]) == (c["b"], moved)
    assert await repo.scip_stale_paths(org, ns, [path]) == {path}
    marked = {path} if when == "rounds" else set()
    assert await repo.scip_stale_marks(org, ns, tier, value=f"revision:{c['a']}") == marked


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", ["held", "retry", "failed", "unapplied"])
async def test_a_native_pass_moves_no_watermark_past_a_batch_that_waits_for_its_move(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, batch: str
) -> None:
    """`a` and `b` change the TypeScript file, `c` the README alone. A native pass built
    `b`, and the fast tier then wrote the file again at `b`, so it reads stale by its age. A
    delayed batch of `a`, which `b` does not follow (`_history`'s `forked`), applies `a`'s
    edges and finds the file-rows fence held for its move (`_publish`): the watermark stays
    at `b`, the batch pending. A native pass from `b` to `c` has no TypeScript change, and
    its move would read the row current at `c`, which holds `b`'s file, under `a`'s edges.
    Its claim finds the batch's apply begun and moves nothing (`BatchPending`), so the file
    stays stale. The batch's move then marks the file at `a`, and the next native pass, from
    `a`, builds it at `c`. A batch whose move fails instead marks the file at `a` before it
    is recorded failed, so the pass from `b` moves the watermark and the file stays stale. A
    held batch whose retry fails before its apply, at the read of its parts, stays pending
    as well. A batch uploaded and not applied, as where the apply worker is off, holds no
    pass."""
    from server.code.app.index import gitrepo
    from server.code.app.index.entry_lock import BatchPending, tier_rows
    from server.code.workers import scip_ts_delta as ts_worker

    key = ts_worker.WATERMARK
    git_dir, c, blobs = _history(tmp_path, [TS, "README.md"], forked=True)
    mirror = Path(git_dir).parent
    (mirror / "README.md").write_text("// c\n")
    _git(mirror, "commit", "-qam", "c")
    c["c"] = _git(mirror, "rev-parse", "HEAD")
    org, ns = unique_org("scip-ts-waiting-batch"), "code-ts-waiting-batch"
    cfg = _entry(monkeypatch, org, ns, git_dir, scip_producer="typescript")
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["b"], blobs["b"])
    delta = ScipDelta(commit=c["b"], files=[_go_file(TS)])
    await apply_delta(repo, org, ns, delta, tier="typescript")
    await _tiers_ran(repo, org, ns, _ago(120), [key], monkeypatch, commit=c["b"])
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(60), c["b"], blobs["b"])
    late = await _upload(repo, org, ns, c["a"], TS, producer="typescript")
    down = BackendUnavailableError("ClickHouse is unavailable")
    if batch in ("held", "retry"):
        with monkeypatch.context() as patch:
            patch.setattr(scip_apply, "_publish", AsyncMock(return_value=False))  # fence held
            await _apply_uploads(org, monkeypatch, None)
    if batch == "retry":
        result = scip_apply.CodeScipApplyResult()
        timed_out = BackendTimeoutError("the statement ran out of time")
        with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
            patch.setattr(CodeRepo, "scip_parts", AsyncMock(side_effect=timed_out))
            await scip_apply._run(result)
        assert result.batches_failed == 1
        assert (await repo.get_scip_batch(org, ns, late) or {}).get("status") == "pending"
    elif batch == "failed":
        result = scip_apply.CodeScipApplyResult()
        with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
            patch.setattr(scip_apply, "_publish", AsyncMock(side_effect=down))
            await scip_apply._run(result)
        assert result.batches_failed == 1
        assert await repo.scip_stale_marks(org, ns, "typescript", value=c["a"]) == {TS}
    assert await repo.get_state(org, ns, key) == c["b"]
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}
    builds: list[tuple[str, str]] = []

    async def harness(co: Path, base: str, head: str, out: Path, *a: Any, **kw: Any) -> None:
        builds.append((base, head))
        if base != c["b"]:  # `b` to `c` changes no TypeScript file: the harness writes none
            files = [_go_file(TS).model_dump()]
            delta = {"delta_version": 1, "commit": head, "files": files}
            await asyncio.to_thread(out.write_text, json.dumps(delta))

    await repo.set_state(org, ns, "git_head", c["c"])
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=c["c"]))
    monkeypatch.setattr(ts_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(ts_worker, "git", AsyncMock())
    monkeypatch.setattr(ts_worker, "_run_harness", harness)
    monkeypatch.setattr(ts_worker, "prepare_dependencies", AsyncMock())
    monkeypatch.setattr(ts_worker, "_lockfile_changed", AsyncMock(return_value=False))

    async def native_pass() -> None:
        async with tier_rows(key, org, ns):  # as `run_tier` runs each entry
            await ts_worker._run_repo(repo, cfg, ts_worker.CodeScipTsDeltaResult())

    if batch in ("failed", "unapplied"):
        try:
            await native_pass()
        finally:  # no later pass of another test applies the batch left pending
            await repo.upsert_scip_batch(
                org,
                ns,
                late,
                commit_sha=c["a"],
                total_parts=1,
                status="failed",
                producer="typescript",
            )
        assert builds == [(c["b"], c["c"])]
        assert await repo.get_state(org, ns, key) == c["c"]
        # the failed batch's mark stands: the file's rows are `a`'s
        assert await repo.scip_stale_paths(org, ns, [TS]) == ({TS} if batch == "failed" else set())
        return
    with pytest.raises(BatchPending):
        await native_pass()
    assert await repo.get_state(org, ns, key) == c["b"]
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}
    await _apply_uploads(org, monkeypatch, None)  # the fence is free: the batch moves
    assert await repo.get_state(org, ns, key) == c["a"]
    assert await repo.scip_stale_marks(org, ns, "typescript", value=f"revision:{c['a']}") == {TS}
    await native_pass()
    assert builds == [(c["b"], c["c"]), (c["a"], c["c"])]
    assert await repo.get_state(org, ns, key) == c["c"]
    assert await repo.scip_stale_paths(org, ns, [TS]) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lost", "change"),
    [("parts", "target"), ("record", "target"), ("parts", "dropped")],
    ids=["parts", "record", "parts-dropped"],
)
async def test_a_batch_past_an_expired_one_whose_apply_began_leaves_its_files_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lost: str, change: str
) -> None:
    """As above, the watermark is at `b`, the file's row newer, and a delayed batch of `a`,
    which `b` does not follow, applies `a`'s rows to it, another symbol than `b`'s, or none,
    removing `b`'s, and finds the fence held for its move. Its parts expire, or its record,
    before a native pass runs, and an upload of `c` changes another file alone. No pass
    applies the late batch again: the upload first marks, at `a`, the commit the tier's
    `applying_key` holds beside the late batch's ID, the files with a compiler row written
    or removed since the key named it, then moves the watermark to `c`. The file stays
    stale, where its row, `b`'s bytes, would read current over `a`'s rows."""
    key, other = "scip_commit_ts", "web/other.ts"
    git_dir, c, blobs = _history(tmp_path, [TS, "README.md"], forked=True)
    mirror = Path(git_dir).parent
    (mirror / "README.md").write_text("// c\n")
    _git(mirror, "commit", "-qam", "c")
    c["c"] = _git(mirror, "rev-parse", "HEAD")
    org, ns = unique_org("scip-ts-expired-batch"), "code-ts-expired-batch"
    _entry(monkeypatch, org, ns, git_dir, scip_producer="typescript")
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["b"], blobs["b"])
    delta = ScipDelta(commit=c["b"], files=[_go_file(TS)])
    await apply_delta(repo, org, ns, delta, tier="typescript")
    await _tiers_ran(repo, org, ns, _ago(120), [key], monkeypatch, commit=c["b"])
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(60), c["b"], blobs["b"])
    symbols = [ScipSymbol(qualified_name="oldTarget", line_start=1, line_end=2)]
    late_file = ScipFile(path=TS, symbols=symbols if change == "target" else [])
    late = await _upload(repo, org, ns, c["a"], producer="typescript", files=[late_file])
    with monkeypatch.context() as patch:
        patch.setattr(scip_apply, "_publish", AsyncMock(return_value=False))  # fence held
        await _apply_uploads(org, monkeypatch, None)
    table = "code_scip_parts" if lost == "parts" else "code_scip_batches"
    ch_client.command(
        f"DELETE FROM loom.{table} WHERE org = {{org:String}} AND batch_id = {{batch:UUID}}",
        parameters={"org": org, "batch": late},
    )
    await _upload(repo, org, ns, c["c"], other, producer="typescript")
    await _apply_uploads(org, monkeypatch, None)
    assert await repo.get_state(org, ns, key) == c["c"]
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["a"]) == {TS}
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}


@pytest.mark.asyncio
async def test_a_batch_past_an_expired_one_that_only_ended_a_mark_leaves_its_file_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """At `a` the TypeScript file's rows call `oldTarget`. `b` changes the call, its delta
    skips the file and marks it stale, and the fast tier then writes the file's row at `b`.
    A delayed batch of `a`, which `b` does not follow (`_history`'s `forked`), finds the file's
    rows unchanged, so it ends the mark and writes no compiler row, and finds the fence held
    for its move. Its parts expire, and an upload of `c` changes another file alone. The
    upload's scan of what the late batch wrote finds the ended mark, so the file stays
    stale, where its rows, `a`'s, would read current with the call `b` changed."""
    key, other = "scip_commit_ts", "web/other.ts"
    git_dir, c, blobs = _history(tmp_path, [TS, "README.md"], forked=True)
    mirror = Path(git_dir).parent
    (mirror / "README.md").write_text("// c\n")
    _git(mirror, "commit", "-qam", "c")
    c["c"] = _git(mirror, "rev-parse", "HEAD")
    org, ns = unique_org("scip-ts-ended-mark"), "code-ts-ended-mark"
    _entry(monkeypatch, org, ns, git_dir, scip_producer="typescript")
    repo = await _repo()
    calls = [ScipSymbol(qualified_name="oldTarget", line_start=1, line_end=2)]
    old = ScipFile(path=TS, symbols=calls)
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(240), c["a"], blobs["a"])
    built = int(_ago(180).replace(tzinfo=UTC).timestamp()) * 1_000_000_000
    with monkeypatch.context() as clock:  # `a`'s build wrote the rows well before the batch
        clock.setattr(rows_module, "version_now", lambda: built)
        await apply_delta(repo, org, ns, ScipDelta(commit=c["a"], files=[old]), tier="typescript")
    skipped = ScipDelta(commit=c["b"], skipped_files=[TS])
    await apply_delta(repo, org, ns, skipped, tier="typescript")
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["b"]) == {TS}
    await _tiers_ran(repo, org, ns, _ago(120), [key], monkeypatch, commit=c["b"])
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(60), c["b"], blobs["b"])
    late = await _upload(repo, org, ns, c["a"], producer="typescript", files=[old])
    with monkeypatch.context() as patch:
        patch.setattr(scip_apply, "_publish", AsyncMock(return_value=False))  # fence held
        await _apply_uploads(org, monkeypatch, None)
    assert await repo.scip_stale_marks(org, ns, "typescript") == set()
    ch_client.command(
        "DELETE FROM loom.code_scip_parts WHERE org = {org:String} AND batch_id = {batch:UUID}",
        parameters={"org": org, "batch": late},
    )
    await _upload(repo, org, ns, c["c"], other, producer="typescript")
    await _apply_uploads(org, monkeypatch, None)
    assert await repo.get_state(org, ns, key) == c["c"]
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["a"]) == {TS}
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}


@pytest.mark.asyncio
@pytest.mark.parametrize("named", ["pass", "batch", "moved", "moved-by-the-previous-build"])
async def test_a_file_an_apply_wrote_before_its_move_reads_stale_while_its_key_names_it(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    """The Python tier's `applying_key` names an apply whose move has not given it up: a
    native pass's, or an uploaded batch's whose first part arrived half an hour before.
    Each file of the tier with a compiler row written since the key's version less the
    clock margin reads stale, and so does one whose mark of the tier was ended since; a
    file written before, after the batch's upload too, and one of another tier, read
    fresh. So does each once the key is given up, or while it names a batch whose move
    landed, as the watermark's row names it and its parts' digest beside its commit. A
    move the previous build wrote names the ID alone, which vouches for no attempt here:
    the files read stale until the key is given up."""
    from server.code.domain.index.compiler_tiers import named_detail
    from server.code.workers import scip_py_delta as py_worker

    org, ns = unique_org("scip-unmoved-read"), "code-unmoved-read"
    before, after, ended = "lib/before.py", "lib/after.py", "lib/ended.py"
    repo = await _repo()
    paths = [before, after, ended, TS]
    a, b = "a" * 40, "b" * 40

    async def build(path: str, minutes: int | None = None, name: str = "") -> None:
        tier = "typescript" if path == TS else "python"
        # a name of its own: a symbol's row is keyed by its name, not its path
        symbols = [ScipSymbol(qualified_name=name or path, line_start=1, line_end=2)]
        delta = ScipDelta(commit=b, files=[ScipFile(path=path, symbols=symbols)])
        with monkeypatch.context() as clock:
            if minutes is not None:  # written that many minutes ago
                at = int(_ago(minutes).replace(tzinfo=UTC).timestamp()) * 1_000_000_000
                clock.setattr(rows_module, "version_now", lambda: at)
            await apply_delta(repo, org, ns, delta, tier=tier)

    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), a)
    for path in (after, ended):  # the rows of the build the watermark vouches for
        await build(path, 170)
    keys = [py_worker.WATERMARK, "scip_commit_ts"]
    await _tiers_ran(repo, org, ns, _ago(120), keys, monkeypatch, commit=a)
    mark = f"scip_stale:python:{ended}"
    await repo.set_states(org, ns, {mark: a})
    await build(before, 20)  # after the batch's upload, before the key named the apply
    uploaded = None if named == "pass" else _ago(30)
    value = f"pass:{b}" if named == "pass" else str(uuid.uuid4())
    digest = "" if named == "pass" else hashlib.sha256(value.encode()).hexdigest()
    applying = f"{py_worker.WATERMARK}_applying"
    await repo.set_state(org, ns, applying, value, detail=named_detail(b, uploaded, digest))
    await build(after, name=f"{after}#2")  # an apply that finds them unchanged writes none
    await build(TS)
    await repo.set_states(org, ns, {mark: ""})
    if named.startswith("moved"):  # its move landed, and the key's give-up failed
        detail = moved_detail(value, digest) if named == "moved" else value
        await repo.set_state(org, ns, py_worker.WATERMARK, b, detail=detail)
    stale = set() if named == "moved" else {after, ended}
    assert await repo.scip_stale_paths(org, ns, paths) == stale
    await repo.set_state(org, ns, applying, "")
    assert await repo.scip_stale_paths(org, ns, paths) == set()


@pytest.mark.asyncio
async def test_every_file_the_cxx_watermark_vouches_for_reads_stale_and_is_marked_after_its_apply(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fast tier's rows and `scip_commit` are at `a`, and the C++ tier's `applying_key`
    names an uploaded batch of `b`, whose apply wrote the rows of a `.cpp` file, a CUDA
    and an Objective-C++ source and a header with no suffix: scip-clang emits a document
    for each file its compile database reaches, and the C++ watermark vouches for each.
    Each reads stale while the key names the apply, and the claim's scan of what the
    expired batch wrote marks each, as it leaves a Python file, which another tier owns,
    to that tier."""
    from server.code.app.index.entry_lock import mark_unmoved_rows, named_batch
    from server.code.domain.index.compiler_tiers import named_detail

    org, ns = unique_org("scip-cxx-unmoved"), "code-cxx-unmoved"
    cxx = ["src/core.cpp", "src/kernel.cu", "src/main.mm", "include/custom"]
    repo = await _repo()
    a, b = "a" * 40, "b" * 40
    _fast_tier_writes(ch_client, org, ns, [*cxx, PY], _ago(180), a)
    await _tiers_ran(repo, org, ns, _ago(120), ["scip_commit", "scip_commit_py"], monkeypatch)
    applying = "scip_commit_applying"
    await repo.set_state(org, ns, applying, str(uuid.uuid4()), detail=named_detail(b, _ago(30)))
    for path, tier in [*((p, "clang") for p in cxx), (PY, "python")]:
        # a name of its own: a symbol's row is keyed by its name, not its path
        symbols = [ScipSymbol(qualified_name=f"newTarget@{path}", line_start=1, line_end=2)]
        delta = ScipDelta(commit=b, files=[ScipFile(path=path, symbols=symbols)])
        await apply_delta(repo, org, ns, delta, tier=tier)
    assert await repo.scip_stale_paths(org, ns, [*cxx, PY]) == set(cxx)
    named = await named_batch(repo, org, ns, "scip_commit")
    assert (named.commit, named.owed) == (b, "expired")  # its record is gone
    await mark_unmoved_rows(repo, org, ns, "scip_commit", named)
    assert await repo.scip_stale_marks(org, ns, "clang", value=b) == set(cxx)
    await repo.set_state(org, ns, applying, "")
    assert await repo.scip_stale_paths(org, ns, [*cxx, PY]) == set(cxx)


@pytest.mark.asyncio
@pytest.mark.parametrize("next_head", ["c", "b", "a"], ids=["moved", "same-window", "back"])
async def test_a_pass_past_an_apply_its_move_did_not_follow_leaves_its_files_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, next_head: str
) -> None:
    """At `a` the Python file calls `oldTarget`, `b` changes the call to `newTarget`, and
    `c` puts `a`'s bytes back. A pass from `a` applies `b`'s edges and finds the file-rows
    fence held for its move (`FileRowsHeld`): the watermark stays at `a`, where the
    window from `a` to `c` holds no Python change and the file's rows are `b`'s. The
    pass's apply named it under the tier's `applying_key`, so the next pass's claim marks
    the file stale at `b` and gives the key up, and the pass moves the watermark to `c`
    with the file stale, where it would read `newTarget` as current. A next pass whose
    branch is still at `b` applies the same window again, which ends the mark, and one
    whose branch went back to `a` finds its tier current and marks the file the same
    way before it restamps."""
    from server.code.app.index import gitrepo
    from server.code.app.index import scip_delta as delta_module
    from server.code.app.index.entry_lock import tier_rows
    from server.code.store.index.base import FileRowsHeld
    from server.code.workers import scip_py_delta as py_worker

    key = py_worker.WATERMARK
    git_dir, c, blobs = _history(tmp_path, [PY], reverted=True)
    org, ns = unique_org("scip-py-unmoved-apply"), "code-py-unmoved-apply"
    cfg = _entry(monkeypatch, org, ns, git_dir, scip_producer="python")
    repo = await _repo()

    def calling(target: str) -> ScipFile:
        calls = [ScipSymbol(qualified_name=target, line_start=1, line_end=2)]
        return ScipFile(path=PY, symbols=calls)

    _fast_tier_writes(ch_client, org, ns, [PY], _ago(180), c["a"], blobs["a"])
    first = ScipDelta(commit=c["a"], files=[calling("oldTarget")])
    await apply_delta(repo, org, ns, first, tier="python")
    await _tiers_ran(repo, org, ns, _ago(120), [key], monkeypatch, commit=c["a"])
    builds: list[tuple[str, str]] = []

    async def harness(co: Path, base: str, head: str, out: Path, **_: Any) -> None:
        builds.append((base, head))
        if (base, head) != (c["a"], c["c"]):  # `a` to `c` changes no Python file: no delta
            target = "newTarget" if head == c["b"] else "oldTarget"
            delta = {"delta_version": 1, "commit": head, "files": [calling(target).model_dump()]}
            await asyncio.to_thread(out.write_text, json.dumps(delta))

    monkeypatch.setattr(py_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(py_worker, "git", AsyncMock())
    monkeypatch.setattr(py_worker, "_run_harness", harness)

    async def native_pass(head: str) -> None:
        await repo.set_state(org, ns, "git_head", head)
        with monkeypatch.context() as patch:
            patch.setattr(gitrepo, "head_sha", AsyncMock(return_value=head))
            async with tier_rows(key, org, ns):  # as `run_tier` runs each entry
                await py_worker._run_repo(repo, cfg, py_worker.CodeScipPyDeltaResult())

    held = FileRowsHeld(f"the file-rows fence of {org}/{ns} is held")
    with monkeypatch.context() as patch:
        patch.setattr(delta_module, "settle_file_rows", AsyncMock(side_effect=held))
        with pytest.raises(FileRowsHeld):
            await native_pass(c["b"])
    assert await repo.get_state(org, ns, key) == c["a"]
    assert await repo.get_state(org, ns, f"{key}_applying") == f"pass:{c['b']}"
    # before any pass recovers it: `b`'s rows stand under `a`'s watermark, the branch at `a`
    await repo.set_state(org, ns, "git_head", c["a"])
    assert await repo.scip_stale_paths(org, ns, [PY]) == {PY}
    # and an incoming answer, which reads the namespace's marks, counts the apply
    assert await repo.scip_stale_sample(org, ns) == {UNMOVED_APPLY}
    assert await repo.scip_stale_sample(org, ns, "python", limit=1) == {UNMOVED_APPLY}
    assert await repo.scip_stale_sample(org, ns, "clang") == set()
    await native_pass(c[next_head])
    built = [] if next_head == "a" else [(c["a"], c[next_head])]
    assert builds == [(c["a"], c["b"]), *built]
    assert await repo.get_state(org, ns, key) == c[next_head]
    assert await repo.get_state(org, ns, f"{key}_applying") == ""
    stale = set() if next_head == "b" else {PY}
    assert await repo.scip_stale_marks(org, ns, "python", value=c["b"]) == stale
    assert await repo.scip_stale_paths(org, ns, [PY]) == stale
    assert await repo.scip_stale_sample(org, ns) == stale


class _Stopped(Exception):
    """The process of a native pass stopped at the step a test names."""


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["none", "after-the-move", "at-the-move", "in-the-apply"])
async def test_a_pass_that_stops_once_its_move_landed_leaves_its_files_current(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stop: str
) -> None:
    """At `a` the Python file calls `oldTarget`, `b` changes the call to `newTarget`, and
    the fast tier indexed the file at `b`. A pass from `a` applies `b`'s edges under the
    key its apply named and stops: after its move wrote the watermark at `b`, before it
    gave the key up; at that write; or in its apply, after its rows and before its marks.
    Two passes then find the tier current at the commit the watermark holds. A move that
    landed names the apply beside `b` in the watermark's row, so the file reads current
    from there, and the first claim gives the key up and marks nothing, as after a pass
    that did not stop. An apply whose move did not land leaves `b`'s rows under `a`'s
    watermark, the branch back at `a`: the claim marks the file stale at `b`."""
    from server.code.app.index import gitrepo
    from server.code.app.index import scip_delta as delta_module
    from server.code.app.index.entry_lock import tier_rows
    from server.code.workers import scip_py_delta as py_worker

    key = py_worker.WATERMARK
    git_dir, c, blobs = _history(tmp_path, [PY])
    org, ns = unique_org("scip-py-stopped-move"), "code-py-stopped-move"
    cfg = _entry(monkeypatch, org, ns, git_dir, scip_producer="python")
    repo = await _repo()

    def calling(target: str) -> ScipFile:
        calls = [ScipSymbol(qualified_name=target, line_start=1, line_end=2)]
        return ScipFile(path=PY, symbols=calls)

    _fast_tier_writes(ch_client, org, ns, [PY], _ago(180), c["a"], blobs["a"])
    first = ScipDelta(commit=c["a"], files=[calling("oldTarget")])
    await apply_delta(repo, org, ns, first, tier="python")
    await _tiers_ran(repo, org, ns, _ago(120), [key], monkeypatch, commit=c["a"])
    _fast_tier_writes(ch_client, org, ns, [PY], _ago(60), c["b"], blobs["b"])
    builds: list[tuple[str, str]] = []

    async def harness(co: Path, base: str, head: str, out: Path, **_: Any) -> None:
        builds.append((base, head))
        delta = {"delta_version": 1, "commit": head, "files": [calling("newTarget").model_dump()]}
        await asyncio.to_thread(out.write_text, json.dumps(delta))

    monkeypatch.setattr(py_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(py_worker, "git", AsyncMock())
    monkeypatch.setattr(py_worker, "_run_harness", harness)

    async def native_pass(head: str) -> None:
        await repo.set_state(org, ns, "git_head", head)
        with monkeypatch.context() as patch:
            patch.setattr(gitrepo, "head_sha", AsyncMock(return_value=head))
            async with tier_rows(key, org, ns):  # as `run_tier` runs each entry
                await py_worker._run_repo(repo, cfg, py_worker.CodeScipPyDeltaResult())

    write = repo.set_state

    async def set_state(o: str, n: str, state_key: str, *args: Any, **kw: Any) -> int:
        if state_key == key:
            raise _Stopped(f"stopped at the write of {key}")
        return await write(o, n, state_key, *args, **kw)

    with monkeypatch.context() as patch:
        if stop == "after-the-move":
            patch.setattr(entry_lock, "give_pass_apply_up", AsyncMock(side_effect=_Stopped()))
        elif stop == "at-the-move":
            patch.setattr(repo, "set_state", set_state)
        elif stop == "in-the-apply":
            patch.setattr(delta_module, "_mark_stale", AsyncMock(side_effect=_Stopped()))
        with pytest.raises(_Stopped) if stop != "none" else contextlib.nullcontext():
            await native_pass(c["b"])
    landed = stop in ("none", "after-the-move")
    held = c["b"] if landed else c["a"]
    assert await repo.get_state(org, ns, key) == held
    applying = "" if stop == "none" else f"pass:{c['b']}"
    assert await repo.get_state(org, ns, f"{key}_applying") == applying
    # before any pass recovers it: a landed move vouches for the apply's rows
    stale = set() if landed else {PY}
    assert await repo.scip_stale_paths(org, ns, [PY]) == stale
    if not landed:  # the branch goes back to the watermark's commit, as the fast tier reads
        _fast_tier_writes(ch_client, org, ns, [PY], _ago(30), c["a"], blobs["a"])
    for _ in range(2):
        await native_pass(held)
    assert builds == [(c["a"], c["b"])]
    assert await repo.get_state(org, ns, key) == held
    assert await repo.get_state(org, ns, f"{key}_applying") == ""
    assert await repo.scip_stale_marks(org, ns, "python") == stale
    assert await repo.scip_stale_marks(org, ns, "python", value=c["b"]) == stale
    assert await repo.scip_stale_paths(org, ns, [PY]) == stale
    assert await repo.scip_stale_sample(org, ns) == stale


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["none", "after-the-move", "at-the-move", "in-the-apply"])
async def test_a_go_pass_that_stops_once_its_move_landed_leaves_its_files_current(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stop: str
) -> None:
    """At `a` the Go file of module `cmd` calls `oldTarget`, `b` changes the call to
    `newTarget`, and the fast tier indexed the file at `b`. A Go pass from `a` applies
    `b`'s edges under the key its apply named and stops: after its move wrote the
    watermark at `b`, before it gave the key up; at that write; or in its apply, after its
    rows and before its marks. Two passes then find the tier current at the commit the
    watermark holds. A move that landed names the apply beside `b` in the watermark's row,
    so the file reads current from there, the first claim gives the key up and marks
    nothing, and a pass at `c` builds the window from `b`, as after a native move with no
    upload. An apply whose move did not land leaves `b`'s rows under `a`'s watermark, the
    branch back at `a`: the claim marks the file stale at `b`."""
    from server.code.app.index import gitrepo
    from server.code.app.index import scip_delta as delta_module
    from server.code.app.index.entry_lock import tier_rows

    key = go_worker.WATERMARK
    git_dir, c, blobs = _history(tmp_path, [GO], reverted=True)
    org, ns = unique_org("scip-go-stopped-move"), "code-go-stopped-move"
    cfg = _entry(monkeypatch, org, ns, git_dir, scip_producer="go")
    repo = await _repo()

    def calling(target: str) -> ScipFile:
        calls = [ScipSymbol(qualified_name=target, line_start=1, line_end=2)]
        return ScipFile(path=GO, symbols=calls)

    _fast_tier_writes(ch_client, org, ns, [GO], _ago(180), c["a"], blobs["a"])
    first = ScipDelta(commit=c["a"], files=[calling("oldTarget")])
    await apply_delta(repo, org, ns, first, tier="go")
    await _tiers_ran(repo, org, ns, _ago(120), [key], monkeypatch, commit=c["a"])
    _fast_tier_writes(ch_client, org, ns, [GO], _ago(60), c["b"], blobs["b"])
    windows = {(c["a"], c["b"]): [GO], (c["b"], c["c"]): [GO]}
    builds: list[tuple[str, str, list[str]]] = []

    async def harness(co: Path, base: str, head: str, out: Path, modules: list[str], cfg_: Any):
        builds.append((base, head, list(modules)))
        target = "newTarget" if head == c["b"] else "oldTarget"
        delta = {"delta_version": 1, "commit": head, "files": [calling(target).model_dump()]}
        await asyncio.to_thread((out / "cmd.json").write_text, json.dumps(delta))
        return Unmasked(b"done cmd\n")

    async def changed(co: Path, base: str, head: str, *, deleted_only: bool = False) -> list[str]:
        return [] if deleted_only else windows.get((base, head), [])

    monkeypatch.setattr(go_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(go_worker, "git", AsyncMock())
    monkeypatch.setattr(go_worker, "_run_harness", harness)
    monkeypatch.setattr(go_worker, "_module_dirs", AsyncMock(return_value=["cmd"]))
    monkeypatch.setattr(go_worker, "_workspace_dirs", AsyncMock(return_value=[]))
    monkeypatch.setattr(go_worker, "_changed_paths", changed)

    async def native_pass(head: str) -> None:
        await repo.set_state(org, ns, "git_head", head)
        with monkeypatch.context() as patch:
            patch.setattr(gitrepo, "head_sha", AsyncMock(return_value=head))
            async with tier_rows(key, org, ns):  # as `run_tier` runs each entry
                await go_worker._run_repo(repo, cfg, go_worker.CodeScipGoDeltaResult())

    write = repo.set_state

    async def set_state(o: str, n: str, state_key: str, *args: Any, **kw: Any) -> int:
        if state_key == key:
            raise _Stopped(f"stopped at the write of {key}")
        return await write(o, n, state_key, *args, **kw)

    with monkeypatch.context() as patch:
        if stop == "after-the-move":
            patch.setattr(entry_lock, "give_pass_apply_up", AsyncMock(side_effect=_Stopped()))
        elif stop == "at-the-move":
            patch.setattr(repo, "set_state", set_state)
        elif stop == "in-the-apply":
            patch.setattr(delta_module, "_mark_stale", AsyncMock(side_effect=_Stopped()))
        with pytest.raises(_Stopped) if stop != "none" else contextlib.nullcontext():
            await native_pass(c["b"])
    landed = stop in ("none", "after-the-move")
    held = c["b"] if landed else c["a"]
    assert await repo.get_state(org, ns, key) == held
    applying = "" if stop == "none" else f"pass:{c['b']}"
    assert await repo.get_state(org, ns, f"{key}_applying") == applying
    # before any pass recovers it: a landed move vouches for the apply's rows
    stale = set() if landed else {GO}
    assert await repo.scip_stale_paths(org, ns, [GO]) == stale
    if not landed:  # the branch goes back to the watermark's commit, as the fast tier reads
        _fast_tier_writes(ch_client, org, ns, [GO], _ago(30), c["a"], blobs["a"])
    for _ in range(2):
        await native_pass(held)
    assert builds == [(c["a"], c["b"], ["cmd"])]
    assert await repo.get_state(org, ns, key) == held
    assert await repo.get_state(org, ns, f"{key}_applying") == ""
    assert await repo.scip_stale_marks(org, ns, "go") == stale
    assert await repo.scip_stale_marks(org, ns, "go", value=c["b"]) == stale
    assert await repo.scip_stale_paths(org, ns, [GO]) == stale
    assert await repo.scip_stale_sample(org, ns) == stale
    if landed:  # `c` puts back `a`'s call: a window from `b`, not a full run
        _fast_tier_writes(ch_client, org, ns, [GO], _ago(20), c["c"], blobs["c"])
        await native_pass(c["c"])
        assert builds[1:] == [(c["b"], c["c"], ["cmd"])]
        assert await repo.get_state(org, ns, key) == c["c"]
        assert await repo.scip_stale_paths(org, ns, [GO]) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["works", "fails"])
@pytest.mark.parametrize("before", [True, False], ids=["before-the-stamp", "after"])
@pytest.mark.parametrize("tier", ["go", "typescript", "python"])
async def test_a_native_pass_on_a_lagging_mirror_leaves_a_later_row_stale(
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tier: str,
    before: bool,
    read: str,
) -> None:
    """This host's mirror ends at `a`; a fast tier whose mirror is ahead wrote the file's
    row at `b`. The window to `a` holds no change to the file, so the pass applies nothing
    of it. A row written before the pass's stamp reads current by its age, so the move
    reads it against `a` and marks it, also when the read of the row's commit in the
    mirror fails, since nothing then ties it to `a`; one written after reads stale by its
    age and gets no mark, which would outlive the next build."""
    from server.code.app.index import gitrepo
    from server.code.workers import scip_py_delta as py_worker
    from server.code.workers import scip_ts_delta as ts_worker

    worker = {"go": go_worker, "typescript": ts_worker, "python": py_worker}[tier]
    path = {"go": GO_A, "typescript": TS, "python": PY}[tier]
    git_dir, c, blobs = _history(tmp_path, [path, "README.md"], ahead=False, changes=("b",))
    org, ns = unique_org(f"scip-{tier}-lag"), f"code-{tier}-lag"
    cfg = _entry(monkeypatch, org, ns, git_dir, scip_producer=tier)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [path], _ago(180), c["base"], blobs["base"])
    await apply_delta(repo, org, ns, ScipDelta(commit=c["base"], files=[_go_file(path)]), tier=tier)
    await _tiers_ran(repo, org, ns, _ago(120), [worker.WATERMARK], monkeypatch, commit=c["base"])
    await repo.set_state(org, ns, "git_head", c["a"])
    # the Python worker stamps its move as it writes it, the others at their pass's start
    after = -1 if tier == "python" else 5
    _fast_tier_writes(ch_client, org, ns, [path], _ago(30 if before else after), c["b"], blobs["b"])
    monkeypatch.setattr(worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(worker, "git", AsyncMock())
    if tier == "go":
        monkeypatch.setattr(worker, "_module_dirs", AsyncMock(return_value=["a"]))
        monkeypatch.setattr(worker, "_changed_paths", AsyncMock(return_value=[]))
    else:
        monkeypatch.setattr(worker, "_run_harness", AsyncMock())  # writes no delta
    if tier == "typescript":
        monkeypatch.setattr(worker, "prepare_dependencies", AsyncMock())
        monkeypatch.setattr(worker, "_lockfile_changed", AsyncMock(return_value=False))
    with monkeypatch.context() as clock:
        if tier != "python":
            clock.setattr(worker, "target_stamp", lambda: _ago(10))
        if read == "fails":
            clock.setattr(gitrepo, "not_contained", AsyncMock(side_effect=OSError("no read")))
        await worker._run_repo(repo, cfg, getattr(worker, _RESULTS[tier])())
    assert await repo.get_state(org, ns, worker.WATERMARK) == c["a"]
    assert await repo.scip_stale_paths(org, ns, [path]) == {path}
    marked = await repo.scip_stale_marks(org, ns, tier, value=f"revision:{c['a']}")
    assert marked == ({path} if before else set())


@pytest.mark.asyncio
async def test_a_reverted_change_ends_the_mark_of_a_row_a_build_did_not_compile(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The fast tier indexed `TS` at `b` before a TypeScript batch of `a` moved the
    watermark, so the move marks it. `c` puts back `a`'s bytes: the row the fast tier
    writes for `c` holds what the compiler rows of `a` describe, and the next move ends
    the mark, though no window lists the file."""
    git_dir, c, blobs = _history(tmp_path, [TS, "README.md"], reverted=True)
    org, ns = unique_org("scip-ts-revert"), "code-ts-revert"
    _entry(monkeypatch, org, ns, git_dir, scip_producer="typescript")
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["base"], blobs["base"])
    delta = ScipDelta(commit=c["a"], files=[_go_file(TS)])
    await apply_delta(repo, org, ns, delta, tier="typescript")
    await _tiers_ran(repo, org, ns, _ago(120), ["scip_commit_ts"], monkeypatch, commit=c["base"])
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(60), c["b"], blobs["b"])
    await _upload(repo, org, ns, c["a"], producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(50))
    assert await repo.scip_stale_marks(org, ns, "typescript", value=f"revision:{c['a']}") == {TS}
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(40), c["c"], blobs["c"])
    await _upload(repo, org, ns, c["c"], producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert await repo.scip_stale_marks(org, ns, "typescript") == set()
    assert await repo.scip_stale_paths(org, ns, [TS]) == set()


# Each tier's producer and file, and the watermark its move writes.
_TIER_FILES = {
    "typescript": ("scip-typescript", TS, "scip_commit_ts"),
    "python": ("scip-python", PY, "scip_commit_py"),
    "clang": ("scip-clang", CPP, "scip_commit"),
}


async def _built_before_a_move(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, org: str, ns: str, tier: str
) -> tuple[CodeRepo, dict[str, Any]]:
    """`tier`'s watermark at `1`, after the fast tier wrote its file; the fast tier then
    builds the file's row of a later change a minute before the next move, as a round
    builds its rows long before it inserts them. Returns that row, not inserted yet."""
    producer, path, _ = _TIER_FILES[tier]
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [path], _ago(180))
    await _upload(repo, org, ns, C1, path, producer=producer)
    await _apply_uploads(org, monkeypatch, _ago(120))
    return repo, build_row("code_files", org=org, namespace=ns, path=path, created_at=_ago(1))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tier", "move"),
    [(t, "upload") for t in sorted(_TIER_FILES)] + [("clang", "native"), ("python", "native")],
)
async def test_a_file_row_built_before_a_move_and_inserted_after_its_read_reads_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tier: str, move: str
) -> None:
    """The fast tier stamps the row as it inserts it, inside the file-rows fence, so the
    row reads newer than the watermark the move wrote, however long before it was built:
    the compiler edges the move vouches for are those of `2`, and the row may hold a
    later commit's bytes. A native move is a C++ or Python pass's, which chooses its stamp
    as it moves (a TypeScript pass's chooses it before its target: see
    `test_a_file_the_fast_tier_writes_while_a_native_build_runs_reads_stale_against_it`)."""
    from server.code.app.index.scip_delta import move_watermark

    producer, path, key = _TIER_FILES[tier]
    org, ns = unique_org(f"scip-{tier}-late-row"), f"code-{tier}-late-row"
    repo, row = await _built_before_a_move(ch_client, monkeypatch, org, ns, tier)
    if move == "upload":
        await _upload(repo, org, ns, C2, path, producer=producer)
        await _apply_uploads(org, monkeypatch, None)
    else:
        await move_watermark(repo, org, ns, tier, C2)
    assert await repo.get_state(org, ns, key) == C2
    assert await repo.scip_stale_paths(org, ns, [path]) == set()  # its old row, current
    await repo.insert_rows("code_files", [row])  # the round's insert lands after the move
    assert await repo.scip_stale_paths(org, ns, [path]) == {path}


@pytest.mark.asyncio
@pytest.mark.parametrize("move", ["upload", "native"])
async def test_a_move_reads_a_file_row_whose_insert_held_the_fence_when_it_began(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, move: str
) -> None:
    """The fast tier's insert holds the fence when the move chose its stamp, with the row
    stamped before it: the move waits for the insert before it reads the rows to tie, and
    so reads the row (`mark_uncovered`). The native move is a Python pass's."""
    from server.code.app.index.scip_delta import move_watermark

    tier = "typescript" if move == "upload" else "python"
    producer, path, key = _TIER_FILES[tier]
    org, ns = unique_org(f"scip-{tier}-fenced-insert"), f"code-{tier}-fenced-insert"
    repo, row = await _built_before_a_move(ch_client, monkeypatch, org, ns, tier)
    client = get_client()
    send, sending, go_on = client.insert, asyncio.Event(), asyncio.Event()

    async def held_send(table: str, rows: Any, *args: Any, **kw: Any) -> Any:
        if table == "loom.code_files" and rows[0].get("namespace") == ns:
            sending.set()
            await go_on.wait()
        return await send(table, rows, *args, **kw)

    read = CodeRepo.paths_written_after
    reads: list[list[str]] = []

    async def recorded(self: CodeRepo, *args: Any, **kw: Any) -> list[str]:
        written = await read(self, *args, **kw)
        reads.append(written)
        return written

    with monkeypatch.context() as patch:
        patch.setattr(client, "insert", held_send)
        patch.setattr(CodeRepo, "paths_written_after", recorded)
        inserting = asyncio.create_task(repo.insert_rows("code_files", [row]))
        await asyncio.wait_for(sending.wait(), 30)
        await asyncio.sleep(3)  # the row's stamp is two seconds before the move's or more
        if move == "upload":
            await _upload(repo, org, ns, C2, path, producer=producer)
            moving = asyncio.create_task(_apply_uploads(org, monkeypatch, None))
        else:
            moving = asyncio.create_task(move_watermark(repo, org, ns, tier, C2))
        await asyncio.sleep(1.5)
        assert not moving.done() and reads == []  # it waits for the insert's fence
        go_on.set()
        await inserting
        await moving
    assert reads == [[path]]
    assert await repo.get_state(org, ns, key) == C2


def _symbol_file(path: str, name: str) -> ScipFile:
    return ScipFile(path=path, symbols=[ScipSymbol(qualified_name=name, line_start=1, line_end=2)])


async def _stage(
    repo: CodeRepo,
    org: str,
    ns: str,
    delta: ScipDelta,
    *,
    producer: str,
    batch: str | None = None,
    commit_sha: str | None = None,
) -> str:
    """Stage `delta` as the one part of `batch`, a new batch when it is None, as the
    release before's `code.scip_ingest` stages a part: one sent again under a pending
    batch's ID replaces the part and the batch's record. So it takes another commit than
    the batch's or a producer of another tier, which this one's refuses, and a record
    commit (`commit_sha`) spelled otherwise than the delta's, as an abbreviated one.
    Returns the batch's id."""
    batch = batch or uuid.uuid4().hex
    payload = delta.model_dump_json()
    digest = hashlib.sha256(payload.encode()).hexdigest()
    await repo.insert_scip_part(org, ns, batch, 0, payload, digest)
    existing = await repo.get_scip_batch(org, ns, batch)
    await repo.upsert_scip_batch(
        org,
        ns,
        batch,
        commit_sha=delta.commit if commit_sha is None else commit_sha,
        base_sha=delta.base,
        total_parts=1,
        producer=producer,
        created_at=existing.get("created_at") if existing else None,
    )
    return batch


async def _names(repo: CodeRepo, org: str, ns: str, path: str) -> set[str]:
    """The qualified names of the file's live compiler-tier symbols."""
    return {
        str(r["qualified_name"]) for r in await repo.live_symbols_for_path(org, ns, path, "scip")
    }


@pytest.mark.asyncio
async def test_a_batch_writes_retires_and_marks_only_the_files_its_tier_owns(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upload whose producer names no tier applies for the C++ one (`tier_for`): its
    document, its deletion and its skip of a Python file leave the Python tier's rows and
    marks as they are, and its C++ file is applied."""
    org, ns = unique_org("scip-tier-owner"), "code-tier-owner"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [PY, CPP], _ago(180))
    python = ScipDelta(commit=C1, files=[_symbol_file(PY, "run")])
    await _stage(repo, org, ns, python, producer="scip-python")
    await _apply_uploads(org, monkeypatch, _ago(120))
    replaced = ScipDelta(commit=C2, files=[_symbol_file(PY, "other"), _symbol_file(CPP, "core")])
    await _stage(repo, org, ns, replaced, producer="")
    await _apply_uploads(org, monkeypatch, _ago(100))
    await _stage(repo, org, ns, ScipDelta(commit=C3, deleted_files=[PY]), producer="")
    await _apply_uploads(org, monkeypatch, _ago(80))
    await _stage(repo, org, ns, ScipDelta(commit=C3, skipped_files=[PY]), producer="")
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, "scip_commit") == C3
    assert await _names(repo, org, ns, PY) == {"run"}
    assert await _names(repo, org, ns, CPP) == {"core"}
    assert await repo.scip_stale_marks(org, ns, "clang") == set()
    assert await repo.scip_stale_paths(org, ns, [PY, CPP]) == set()


@pytest.mark.asyncio
async def test_an_attempt_of_other_parts_under_a_batch_s_id_leaves_the_first_s_files_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch's first attempt applies `web/app.ts`, and its move is held (`_publish`). The
    uploader then sends other parts under the same ID and commit, listing only
    `web/b.ts`, as `code.scip_ingest` takes a part of a pending batch again. Their attempt
    moves the watermark: `web/app.ts`, whose rows the first attempt wrote, reads stale
    against it, and `web/b.ts` current."""
    org, ns = unique_org("scip-ts-parts"), "code-ts-parts"
    other = "web/b.ts"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, other], _ago(180))
    first = ScipDelta(commit=C1, files=[_symbol_file(TS, "app")])
    batch = await _stage(repo, org, ns, first, producer="scip-typescript")

    async def held(*_args: Any, **_kw: Any) -> bool:
        return False

    with monkeypatch.context() as patch:
        patch.setattr(scip_apply, "_publish", held)
        await _apply_uploads(org, monkeypatch, _ago(120))
    assert await _names(repo, org, ns, TS) == {"app"}
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}
    second = ScipDelta(commit=C1, files=[_symbol_file(other, "b")])
    await _stage(repo, org, ns, second, producer="scip-typescript", batch=batch)
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, "scip_commit_ts") == C1
    assert await repo.scip_stale_paths(org, ns, [TS, other]) == {TS}


@pytest.mark.asyncio
@pytest.mark.parametrize("built", [True, False], ids=["after-a-build", "first-build"])
async def test_a_replacement_of_another_file_as_the_move_lands_leaves_both_files_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, built: bool
) -> None:
    """A batch of `C2` lists `web/app.ts` alone, and its apply last reads its parts before an
    upload replaces them with a delta that lists only `web/b.ts`, a file `C2` changed too.
    The move that follows vouches for neither file: the watermark goes back to where it
    was, and both read stale. The next pass applies the parts stored and moves it:
    `web/b.ts` reads current, and `web/app.ts`, whose rows the replaced parts wrote, stays
    stale."""
    org, ns, other = unique_org("scip-ts-landing"), "code-ts-landing", "web/b.ts"
    repo = await _repo()
    if built:
        _fast_tier_writes(ch_client, org, ns, [TS, other], _ago(300))
        both = ScipDelta(commit=C1, files=[_symbol_file(TS, "app.c1"), _symbol_file(other, "b.c1")])
        await _stage(repo, org, ns, both, producer="scip-typescript")
        await _apply_uploads(org, monkeypatch, _ago(240))
        assert await repo.scip_stale_paths(org, ns, [TS, other]) == set()
    before = await repo.get_state_entry(org, ns, "scip_commit_ts")
    _fast_tier_writes(ch_client, org, ns, [TS, other], _ago(180))
    first = ScipDelta(commit=C2, base=C1, files=[_symbol_file(TS, "app.c2")])
    batch = await _stage(repo, org, ns, first, producer="scip-typescript")
    second = ScipDelta(commit=C2, base=C1, files=[_symbol_file(other, "b.c2")])
    publish = scip_apply._publish

    async def replaced(*args: Any, **kw: Any) -> bool:
        await _stage(repo, org, ns, second, producer="scip-typescript", batch=batch)
        return await publish(*args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(scip_apply, "_publish", replaced)
        await _apply_uploads(org, monkeypatch, _ago(120))
    after = await repo.get_state_entry(org, ns, "scip_commit_ts") or {}
    kept = {k: v for k, v in (before or {}).items() if k != "version"}
    if built:
        assert {k: v for k, v in after.items() if k != "version"} == kept
    else:
        assert (before, after.get("value")) == (None, "")
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "pending"
    assert await repo.scip_stale_paths(org, ns, [TS, other]) == {TS, other}

    await _apply_uploads(org, monkeypatch, _ago(60))
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await repo.get_state(org, ns, "scip_commit_ts") == C2
    assert await _names(repo, org, ns, other) == {"b.c2"}
    assert await repo.scip_stale_paths(org, ns, [TS, other]) == {TS}


def _no_margin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read an attempt's rows from its key's own version: the store and the worker run on one
    clock here, and the test's builds are less than the clock margin apart."""
    for module in (scip_apply, compiler_tiers):
        monkeypatch.setattr(module, "named_since", lambda version: version)


@pytest.mark.asyncio
@pytest.mark.parametrize("next_", ["itself", "a-later-batch", "a-native-pass", "a-native-clear"])
async def test_a_file_a_replacement_leaves_out_once_its_batch_moved_reads_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, next_: str
) -> None:
    """A batch of `C2` lists `web/app.ts` alone, and an upload replaces its parts with a
    delta that lists only `web/b.ts` once the move is checked, as the batch is recorded
    applied. The watermark stands, and the batch is pending again. The next to write it, be
    it the batch itself, a later batch of the same pass, a native pass's claim or one that
    clears it before it builds, marks `web/app.ts`, whose rows no stored part holds, before it
    takes the record of the attempt that wrote them. The files of the batch before, which
    was uploaded with this one and applied in the same pass, are not marked."""
    from server.code.app.index.entry_lock import (
        built_from,
        built_version,
        check_unmoved,
        claim_tier_rows,
        tier_rows,
    )

    _no_margin(monkeypatch)
    key, other, files = "scip_commit_ts", "web/b.ts", [TS, "web/b.ts", "web/o.ts", "web/c.ts"]
    org, ns = unique_org("scip-ts-reopened"), "code-ts-reopened"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, files, _ago(300))
    deltas = [
        ScipDelta(commit=C1, files=[_symbol_file(f, f"{f}.c1") for f in files]),
        ScipDelta(commit=C2, base=C1, files=[_symbol_file(TS, "app.c2")]),
    ]
    if next_ == "a-later-batch":
        later = ScipDelta(commit="e" * 40, base=C2, files=[_symbol_file("web/c.ts", "c.c3")])
        deltas.append(later)
    batches = []
    for n, delta in enumerate(deltas):  # in the poll's order
        with monkeypatch.context() as clock:
            clock.setattr(scip_staging, "_now", lambda n=n: _ago(250 - n))
            batches.append(await _stage(repo, org, ns, delta, producer="scip-typescript"))
    batch, replaced = batches[1], [False]
    second = ScipDelta(commit=C2, base=C1, files=[_symbol_file(other, "b.c2")])
    upsert = CodeRepo.upsert_scip_batch

    async def records(self: CodeRepo, *args: Any, **kw: Any) -> None:
        if (kw.get("status"), kw["commit_sha"], replaced[0]) == ("applied", C2, False):
            replaced[0] = True
            await _stage(repo, org, ns, second, producer="scip-typescript", batch=batch)
        await upsert(self, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(CodeRepo, "upsert_scip_batch", records)
        await _apply_uploads(org, monkeypatch, _ago(120))
    assert replaced == [True]
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "pending"
    if next_.startswith("a-native"):
        assert await repo.scip_stale_marks(org, ns, "typescript") == set()
        async with tier_rows(key, org, ns):  # as `run_tier` runs each entry
            if next_ == "a-native-pass":
                await claim_tier_rows(repo, org, ns)
            else:
                moved = await repo.get_state_entry(org, ns, key) or {}
                built_from(key, org, ns, int(moved["version"]))
                await check_unmoved(repo, org, ns)
                await repo.set_state(org, ns, key, "", past=built_version(org, ns))
    if next_ != "itself":
        assert await repo.scip_stale_marks(org, ns, "typescript") == {TS}
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await _names(repo, org, ns, other) == {"b.c2"}
    assert await repo.scip_stale_paths(org, ns, files) == {TS}


class _Killed(BaseException):
    """The process stops here: no handler of the run writes anything more."""


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", ["before-the-move", "once-it-lands", "as-the-run-stops"])
@pytest.mark.parametrize("writer", ["a-batch", "a-native-pass", "a-pass-of-its-commit"])
async def test_a_file_a_replacement_leaves_out_as_another_writer_moves_reads_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, writer: str, sent: str
) -> None:
    """A batch of `C2` lists `web/app.ts` alone and is applied. Another batch of its commit,
    or a native pass from it, to a later commit or to its own, as a Go pass that builds every
    module after an upload's batch, then applies `web/c.ts`, and as it moves the watermark,
    whose row held the only record of the first apply, an upload replaces the first batch's part
    with one that lists only `web/b.ts`: before the move, once it landed, or as the run
    stops past it. That move does not stand over the replaced parts, and the next writer
    marks `web/app.ts`, whose rows no stored part holds. Once both applied, it alone reads
    stale."""
    _no_margin(monkeypatch)
    key, other, listed = "scip_commit_ts", "web/b.ts", "web/c.ts"
    org, ns = unique_org("scip-ts-over"), "code-ts-over"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, other, listed], _ago(300))
    files = [_symbol_file(f, f"{f}.c1") for f in (TS, other, listed)]
    first = ScipDelta(commit=C2, base=C1, files=[_symbol_file(TS, "app.c2")])
    for delta in (ScipDelta(commit=C1, files=files), first):
        batch = await _stage(repo, org, ns, delta, producer="scip-typescript")
        await _apply_uploads(org, monkeypatch, _ago(120))
    found = await repo.get_state_entry(org, ns, key) or {}
    second = ScipDelta(commit=C2, base=C1, files=[_symbol_file(other, "b.c2")])
    commit = C3 if writer == "a-native-pass" else C2
    later = ScipDelta(commit=commit, base=C2, files=[_symbol_file(listed, "c.later")])
    set_state, replaced = CodeRepo.set_state, [False]

    async def moves(self: CodeRepo, o: str, n: str, k: str, *args: Any, **kw: Any) -> int:
        """The first write of the watermark, with the replacement beside it."""
        if (k, replaced[0]) != (key, False):
            return await set_state(self, o, n, k, *args, **kw)
        replaced[0] = True
        if sent == "before-the-move":
            await _stage(repo, org, ns, second, producer="scip-typescript", batch=batch)
        written = await set_state(self, o, n, k, *args, **kw)
        if sent != "before-the-move":
            await _stage(repo, org, ns, second, producer="scip-typescript", batch=batch)
        if sent == "as-the-run-stops":
            raise _Killed
        return written

    async def native_pass() -> None:
        cfg = repo_config(org=org, namespace=ns, scip_producer="typescript")
        async with entry_lock.tier_rows(key, org, ns):  # as `run_tier` runs each entry
            past = (await compiler_tier.read_watermark(repo, cfg, key)).version
            await apply_delta(repo, org, ns, later, tier="typescript")
            await scip_delta.move_watermark(repo, org, ns, "typescript", commit, past=past)

    stops: Any = contextlib.nullcontext()
    if sent == "as-the-run-stops":
        stops = pytest.raises(_Killed)
    elif writer != "a-batch":
        stops = pytest.raises(entry_lock.BatchPending)
    with monkeypatch.context() as patch:
        patch.setattr(CodeRepo, "set_state", moves)
        if writer == "a-batch":
            with monkeypatch.context() as clock:  # no row of the first apply follows this upload
                clock.setattr(scip_staging, "_now", lambda: _ago(-1))
                await _stage(repo, org, ns, later, producer="scip-typescript")
            with stops:
                await _apply_uploads(org, monkeypatch, _ago(60))
        else:
            with stops:
                await native_pass()
    assert replaced == [True]
    if sent != "as-the-run-stops":  # the move was taken back
        after = await repo.get_state_entry(org, ns, key) or {}
        assert {**after, "version": 0} == {**found, "version": 0}
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert await _names(repo, org, ns, other) == {"b.c2"}
    assert TS in await repo.scip_stale_marks(org, ns, "typescript")
    if writer != "a-batch":
        await native_pass()
    assert await repo.get_state(org, ns, key) == commit
    assert await _names(repo, org, ns, listed) == {"c.later"}
    assert await repo.scip_stale_paths(org, ns, [TS, other, listed]) == {TS}


@pytest.mark.asyncio
@pytest.mark.parametrize("run", ["the-worker", "a-kept-delta"])
async def test_a_full_run_marks_the_files_of_a_replaced_batch_its_index_leaves_out(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, run: str
) -> None:
    """The C++ full run lists the files under `src`, `base` and `programs` and retires none, and
    a batch wrote one under `utils` and one under `src`. As the run moves the watermark, an
    upload replaces that batch's part with one that lists neither. The move stands, since the
    next run would index the whole tree again, and the file under `utils`, whose rows no stored
    part and no index holds, reads stale. So with the delta of a run that was kept and is
    applied by `loom code scip-full --apply-delta`."""
    from server.cli import code_scip
    from server.code.app.index import scip_full
    from server.code.app.index.delta_file import open_delta

    _no_margin(monkeypatch)
    key, left, both, other = "scip_commit", "utils/a.cpp", "src/b.cpp", "src/c.cpp"
    org, ns = unique_org("scip-full-over"), "code-full-over"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [left, both, other], _ago(300))
    first = ScipDelta(commit=C1, files=[_symbol_file(f, f"{f}.c1") for f in (left, both)])
    batch = await _stage(repo, org, ns, first, producer="scip-clang")
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert await repo.scip_stale_paths(org, ns, [left, both]) == set()
    second = ScipDelta(commit=C1, files=[_symbol_file(other, "c.c1")])
    set_state, replaced = CodeRepo.set_state, [False]

    async def moves(self: CodeRepo, o: str, n: str, k: str, *args: Any, **kw: Any) -> int:
        if (k, replaced[0]) == (key, False):
            replaced[0] = True
            await _stage(repo, org, ns, second, producer="scip-clang", batch=batch)
        return await set_state(self, o, n, k, *args, **kw)

    full = ScipDelta(commit=C2, files=[_symbol_file(both, "b.c2")]).model_dump_json()

    async def harness(checkout: Path, scip_clang: Path, delta_path: Path, **kw: Any) -> Any:
        await asyncio.to_thread(delta_path.write_text, full)
        return 0, "", Unmasked(b"")

    monkeypatch.setattr(scip_full, "move_checkout", AsyncMock())
    monkeypatch.setattr(scip_full, "run_full_harness", harness)
    cfg = repo_config(org=org, namespace=ns)
    with monkeypatch.context() as patch:
        patch.setattr(CodeRepo, "set_state", moves)
        async with entry_lock.tier_rows(key, org, ns):  # as `run_tier` runs each entry
            clang, kept = tmp_path / "scip-clang", tmp_path / "kept.json"
            if run == "the-worker":
                await scip_full.full_index(repo, cfg, tmp_path, tmp_path, clang, C2, timeout_s=60)
            else:
                await asyncio.to_thread(kept.write_text, full)
                args = argparse.Namespace(apply_delta=str(kept))
                await code_scip._scip_apply_only(args, repo, org, ns, C2, open_delta(kept))
    assert replaced == [True]
    assert await repo.get_state(org, ns, key) == C2
    assert await repo.get_state(org, ns, f"{key}_applying") == ""
    assert await repo.get_state(org, ns, scip_full.FULL_DONE_AT)
    assert await repo.scip_stale_marks(org, ns, "clang") == {left}
    assert await repo.scip_stale_paths(org, ns, [left, both]) == {left}


@pytest.mark.asyncio
async def test_a_part_stored_before_its_record_reads_pending_counts_as_replaced(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`code.scip_ingest` stores a part, then writes its applied batch's record pending again.
    A writer of the tier that looks between the two marks the file the batch wrote where the
    part holds other bytes, and none where it is the one applied, sent once more."""
    from server.code.app.index.entry_lock import claim_tier_rows

    _no_margin(monkeypatch)
    key, org, ns = "scip_commit_ts", unique_org("scip-ts-stored"), "code-ts-stored"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, "web/b.ts"], _ago(300))
    first, second = (
        ScipDelta(commit=C1, files=[_symbol_file(path, "f")]).model_dump_json()
        for path in (TS, "web/b.ts")
    )
    batch = uuid.uuid4().hex
    await _send(org, ns, batch, C1, [first], 0)
    await _apply_uploads(org, monkeypatch, _ago(120))
    for payload, stale in ((first, set()), (second, {TS})):
        digest = hashlib.sha256(payload.encode()).hexdigest()
        await repo.insert_scip_part(org, ns, batch, 0, payload, digest)
        assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
        async with entry_lock.tier_rows(key, org, ns):
            await claim_tier_rows(repo, org, ns)
        assert await repo.scip_stale_paths(org, ns, [TS]) == stale


@pytest.mark.asyncio
async def test_a_batch_applied_with_its_key_left_keeps_its_files_current(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second batch moved over the first, looked at its parts and was recorded applied, and
    the write that gives its key up failed. An upload then replaces the first batch's part. The
    key's record of the first batch is settled, so the next writer marks no file of the second,
    which no pass applies again."""
    from server.code.app.index.entry_lock import claim_tier_rows

    _no_margin(monkeypatch)
    key, listed = "scip_commit_ts", "web/c.ts"
    org, ns = unique_org("scip-ts-key-left"), "code-ts-key-left"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, listed], _ago(300))
    first = ScipDelta(commit=C1, files=[_symbol_file(TS, "app")])
    batch = await _stage(repo, org, ns, first, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(120))
    later = ScipDelta(commit=C1, files=[_symbol_file(listed, "c")])
    await _stage(repo, org, ns, later, producer="scip-typescript")
    with monkeypatch.context() as patch:
        patch.setattr(scip_apply, "_give_key_up", AsyncMock())
        await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, f"{key}_applying")
    second = ScipDelta(commit=C1, files=[_symbol_file("web/b.ts", "b")])
    await _stage(repo, org, ns, second, producer="scip-typescript", batch=batch)
    async with entry_lock.tier_rows(key, org, ns):
        await claim_tier_rows(repo, org, ns)
    assert await repo.scip_stale_paths(org, ns, [listed]) == set()


@pytest.mark.asyncio
async def test_parts_sent_again_once_an_applied_batch_s_expired_mark_no_file_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch is applied, its part expires, and its uploader sends the ID a part of other
    bytes. That part replaces none, so the batch stays applied and no pass applies it: the
    tier's next writer leaves the file its apply wrote current."""
    from server.code.app.index.entry_lock import claim_tier_rows

    _no_margin(monkeypatch)
    org, ns = unique_org("scip-ts-resent"), "code-ts-resent"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, "web/b.ts"], _ago(300))
    first, second = (
        [ScipDelta(commit=C1, files=[_symbol_file(path, "f")]).model_dump_json()]
        for path in (TS, "web/b.ts")
    )
    batch = uuid.uuid4().hex
    await _send(org, ns, batch, C1, first, 0)
    await _apply_uploads(org, monkeypatch, _ago(120))
    ch_client.command(
        "DELETE FROM loom.code_scip_parts WHERE org = {org:String} AND batch_id = {batch:UUID}",
        parameters={"org": org, "batch": batch},
    )
    await _send(org, ns, batch, C1, second, 0)
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    async with entry_lock.tier_rows("scip_commit_ts", org, ns):
        await claim_tier_rows(repo, org, ns)
    assert await repo.scip_stale_paths(org, ns, [TS]) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("after", ["the-batch", "a-pass"])
@pytest.mark.parametrize("lands", ["before-the-clear", "after-the-clear"])
async def test_a_clear_keeps_the_batch_it_takes_the_record_of_for_the_next_writer(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, lands: str, after: str
) -> None:
    """A pass clears its watermark before it builds in full, as the Go tier's module failure
    does, and its worker stops as the clear lands. An upload replaces a part of the batch the
    watermark recorded, after the pass looked at its parts (`check_unmoved`), before the
    clear or after it. The next to write the tier's rows, that batch or a pass, marks the
    file the batch's first apply wrote and its new parts leave out."""
    key = "scip_commit_ts"
    org, ns = unique_org("scip-ts-clear"), "code-ts-clear"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, "web/b.ts"], _ago(300))
    first, second = (
        ScipDelta(commit=C1, files=[_symbol_file(path, "f")]) for path in (TS, "web/b.ts")
    )
    batch = await _stage(repo, org, ns, first, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(120))
    cfg = repo_config(org=org, namespace=ns, scip_producer="typescript")
    write = CodeRepo.set_state

    async def stops(self: CodeRepo, *args: Any, **kw: Any) -> int:
        await write(self, *args, **kw)
        raise RuntimeError("the worker stopped")

    async with entry_lock.tier_rows(key, org, ns):  # as `run_tier` runs each entry
        past = (await compiler_tier.read_watermark(repo, cfg, key)).version
        await entry_lock.check_unmoved(repo, org, ns)
        if lands == "before-the-clear":
            await _stage(repo, org, ns, second, producer="scip-typescript", batch=batch)
        with monkeypatch.context() as patch, pytest.raises(RuntimeError, match="stopped"):
            patch.setattr(CodeRepo, "set_state", stops)
            await entry_lock.clear_watermark(repo, org, ns, key, detail="a full run", past=past)
    if lands == "after-the-clear":
        await _stage(repo, org, ns, second, producer="scip-typescript", batch=batch)
    assert await repo.get_state(org, ns, key) == ""
    assert await repo.scip_stale_paths(org, ns, [TS, "web/b.ts"]) == {TS, "web/b.ts"}
    if after == "a-pass":
        async with entry_lock.tier_rows(key, org, ns):
            await entry_lock.claim_tier_rows(repo, org, ns)
        assert await repo.scip_stale_marks(org, ns, "typescript") == {TS}
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.scip_stale_paths(org, ns, [TS, "web/b.ts"]) == {TS}


@pytest.mark.asyncio
async def test_a_batch_applied_again_past_a_clear_keeps_the_rows_of_its_first_apply(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass clears the watermark a batch moved, and the batch is left to apply the same parts
    again, as by `loom code scip-retry`: it writes no row, as its rows are there. Its move
    keeps the version its first apply's rows are read from, so the file its parts, replaced
    after that, leave out is marked."""
    _no_margin(monkeypatch)
    key = "scip_commit_ts"
    org, ns = unique_org("scip-ts-again"), "code-ts-again"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, "web/b.ts"], _ago(300))
    first, second = (
        ScipDelta(commit=C1, files=[_symbol_file(path, "f")]) for path in (TS, "web/b.ts")
    )
    batch = await _stage(repo, org, ns, first, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(120))
    cfg = repo_config(org=org, namespace=ns, scip_producer="typescript")
    async with entry_lock.tier_rows(key, org, ns):  # as `run_tier` runs each entry
        past = (await compiler_tier.read_watermark(repo, cfg, key)).version
        await entry_lock.check_unmoved(repo, org, ns)
        await entry_lock.clear_watermark(repo, org, ns, key, detail="a full run", past=past)
    for delta in (first, second):
        await _stage(repo, org, ns, delta, producer="scip-typescript", batch=batch)
        await _apply_uploads(org, monkeypatch, _ago(60))
        assert await repo.get_state(org, ns, key) == C1
    assert await repo.scip_stale_paths(org, ns, [TS, "web/b.ts"]) == {TS}


@pytest.mark.asyncio
async def test_a_moved_batch_left_to_apply_the_same_parts_again_marks_nothing(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch moved the watermark and is pending with the parts it moved for, as an
    operator's `loom code scip-retry` leaves it, or a run that stopped before the batch was
    recorded applied. A native pass that claims the tier marks none of its files: the stored
    parts still hold their rows."""
    from server.code.app.index.entry_lock import claim_tier_rows, tier_rows

    org, ns = unique_org("scip-ts-retried"), "code-ts-retried"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180))
    delta = ScipDelta(commit=C1, files=[_symbol_file(TS, "app")])
    batch = await _stage(repo, org, ns, delta, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(120))
    await _stage(repo, org, ns, delta, producer="scip-typescript", batch=batch)
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "pending"
    async with tier_rows("scip_commit_ts", org, ns):  # as `run_tier` runs each entry
        await claim_tier_rows(repo, org, ns)
    assert await repo.scip_stale_marks(org, ns, "typescript") == set()
    assert await repo.scip_stale_paths(org, ns, [TS]) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", ["recorded", "record-failed"])
@pytest.mark.parametrize("late", ["applies", "deletes"])
async def test_a_late_batch_leaves_the_files_a_later_build_wrote(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, late: str, recorded: str
) -> None:
    """`a` and `b` hold the same bytes of `web/app.ts`, and `b` changes only the project's
    `tsconfig.json`, which resolves the file's import elsewhere. The build of `b` applied,
    then the late batch of `a`, which `b` follows: its rows would read current, as the
    file's bytes are `b`'s too, with `a`'s answers. The batch leaves the file as `b`'s
    build wrote it, whether it lists the file or deletes it, marked stale at `a`: its move
    takes the watermark back to `a`, which vouches for none of `b`'s rows, and the tier's
    next build, from `a`, applies the file again. Where the batch's move landed and its
    applied record did not, the next pass applies it late again and leaves the same."""
    git_dir, c, blobs = _history(tmp_path, ["web/tsconfig.json", TS])
    org, ns = unique_org("scip-ts-late"), "code-ts-late"
    _entry(monkeypatch, org, ns, git_dir)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["b"], blobs["b"])
    built = ScipDelta(commit=c["b"], files=[_symbol_file(TS, "b.f")])
    await _stage(repo, org, ns, built, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(120))
    if late == "applies":
        older = ScipDelta(commit=c["a"], files=[_symbol_file(TS, "a.f")])
    else:
        older = ScipDelta(commit=c["a"], deleted_files=[TS])
    batch = await _stage(repo, org, ns, older, producer="scip-typescript")
    if recorded == "record-failed":
        upsert = CodeRepo.upsert_scip_batch

        async def unrecorded(self: CodeRepo, *args: Any, **kw: Any) -> None:
            if kw.get("status") == "applied":
                raise RuntimeError("the applied record did not land")
            await upsert(self, *args, **kw)

        result = scip_apply.CodeScipApplyResult()
        with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
            patch.setattr(CodeRepo, "upsert_scip_batch", unrecorded)
            patch.setattr(store_base, "_now", lambda: _ago(90))
            patch.setattr(scip_apply, "naive_utc_now_seconds", lambda: _ago(90))
            await scip_apply._run(result)
        assert result.batches_failed == 1
        assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]  # the move landed
        assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "pending"
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert await _names(repo, org, ns, TS) == {"b.f"}
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["a"]) == {TS}
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    # A batch of `base`, older still, then finds the watermark at `a` and the `b` its move
    # kept, and keeps `b`, the later of the two, as it moves the watermark back again.
    oldest = ScipDelta(commit=c["base"], files=[_symbol_file(TS, "base.f")])
    await _stage(repo, org, ns, oldest, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(45))
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["base"]
    assert await _names(repo, org, ns, TS) == {"b.f"}
    # Another batch of `a`, under its own ID, finds the watermark at `base` and `b` kept
    # beside it, which follows `a`: this batch is late too and leaves the file as well.
    again = ScipDelta(commit=c["a"], files=[_symbol_file(TS, "a.g")])
    second = await _stage(repo, org, ns, again, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert await _names(repo, org, ns, TS) == {"b.f"}
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}
    assert (await repo.get_scip_batch(org, ns, second) or {}).get("status") == "applied"
    # A build of `b` again is not late: it applies the file, ends the mark and moves the
    # watermark to `b` keeping no later commit, so a batch it follows reads late by it alone.
    rebuilt = ScipDelta(commit=c["b"], files=[_symbol_file(TS, "b.g")])
    await _stage(repo, org, ns, rebuilt, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(15))
    entry = await repo.get_state_entry(org, ns, "scip_commit_ts")
    assert entry is not None and entry["value"] == c["b"]
    assert moved_detail_of(entry["detail"])[2] == ""
    assert await _names(repo, org, ns, TS) == {"b.g"}
    assert await repo.scip_stale_paths(org, ns, [TS]) == set()


@pytest.mark.asyncio
async def test_a_late_batch_leaves_a_file_whose_later_build_only_retired_an_edge(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` and `b` hold the same bytes of `web/app.ts`, and `b` changes only the project's
    `tsconfig.json`, so the file's call to `lib.g` resolves nowhere at `b`. The build of
    `a` wrote the file's symbol and the call, and the build of `b` kept the symbol, which
    did not change and so keeps `a`'s commit, and retired the call: no live row of the
    file is `b`'s. A late batch of `a` then finds the retirement, which `b`'s build
    wrote, and leaves the file without the call, marked stale at `a`."""
    lib = "web/lib.ts"
    git_dir, c, blobs = _history(tmp_path, ["web/tsconfig.json", TS, lib])
    org, ns = unique_org("scip-ts-retired"), "code-ts-retired"
    _entry(monkeypatch, org, ns, git_dir)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, lib], _ago(180), c["b"], blobs["b"])
    call = ScipEdge(from_qualified_name="app.f", to_qualified_name="lib.g", line=1)

    def importer(*edges: ScipEdge) -> ScipFile:
        return ScipFile(path=TS, symbols=_symbol_file(TS, "app.f").symbols, edges=list(edges))

    built = ScipDelta(commit=c["a"], files=[importer(call), _symbol_file(lib, "lib.g")])
    await _stage(repo, org, ns, built, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(150))
    assert len(await repo.live_edges_for_path(org, ns, TS, "scip")) == 1
    # `b` also drops `lib.g`, so the symbol is retired too
    rebuilt = ScipDelta(commit=c["b"], files=[importer(), ScipFile(path=lib)])
    await _stage(repo, org, ns, rebuilt, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert await repo.live_edges_for_path(org, ns, TS, "scip") == []
    for table, path in (("code_edges", TS), ("code_symbols", lib)):
        retired = ch_client.query(
            f"SELECT toString(argMax(indexed_commit, version)) FROM loom.{table}"
            " WHERE org = {org:String} AND namespace = {ns:String} AND path = {path:String}"
            " AND tier = 'scip'",
            parameters={"org": org, "ns": ns, "path": path},
        ).result_rows
        assert retired[0][0].rstrip("\0") == c["b"], table  # `b`'s build's retirement
    late = ScipDelta(commit=c["a"], files=[importer(call)])
    await _stage(repo, org, ns, late, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert await repo.live_edges_for_path(org, ns, TS, "scip") == []
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["a"]) == {TS}


@pytest.mark.asyncio
@pytest.mark.parametrize("at", ["replaced", "unknown"])
async def test_a_late_batch_applies_a_file_whose_rows_no_build_up_to_the_later_commit_wrote(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, at: str
) -> None:
    """`main` runs `base`, `b`, and `a` is on a branch a push replaced, which `b` does not
    contain, as is a commit no mirror here holds. A build of that commit wrote `web/app.ts`,
    then `b`'s build moved the watermark without the file, and a late batch of `base`, which
    `b` follows, lists it: the rows are no build's up to `b`, which its move back stands
    for, so the batch applies the file."""
    git_dir, c, blobs = _history(tmp_path, [TS, "web/b.ts"], forked=True)
    org, ns = unique_org("scip-ts-orphan"), "code-ts-orphan"
    _entry(monkeypatch, org, ns, git_dir)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["b"], blobs["b"])
    orphan = c["a"] if at == "replaced" else "f" * 40
    built = ScipDelta(commit=orphan, files=[_symbol_file(TS, "orphan.f")])
    await _stage(repo, org, ns, built, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(150))
    later = ScipDelta(commit=c["b"], files=[_symbol_file("web/b.ts", "b.g")])
    await _stage(repo, org, ns, later, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert await _names(repo, org, ns, TS) == {"orphan.f"}
    oldest = ScipDelta(commit=c["base"], files=[_symbol_file(TS, "base.f")])
    await _stage(repo, org, ns, oldest, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["base"]
    assert await _names(repo, org, ns, TS) == {"base.f"}


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["held", "fails"])
async def test_other_parts_under_a_moved_batch_s_id_read_stale_until_they_move(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    """A batch's first attempt applies `web/app.ts` and moves the watermark, and its
    applied record does not land, so it stays pending. The uploader then sends other parts
    under the same ID and commit, listing `web/b.ts`, and their attempt applies and is
    held before its move. The watermark names the batch's ID, but it moved for the first
    attempt's parts: `web/b.ts`, which only the second wrote, reads stale until its move,
    and then current. An attempt of those parts whose move fails instead is not the one
    that moved: it marks `web/b.ts` stale and the batch is recorded failed."""
    org, ns = unique_org("scip-ts-reparted"), "code-ts-reparted"
    other = "web/b.ts"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, other], _ago(180))
    first = ScipDelta(commit=C1, files=[_symbol_file(TS, "app")])
    batch = await _stage(repo, org, ns, first, producer="scip-typescript")
    upsert = CodeRepo.upsert_scip_batch

    async def unrecorded(self: CodeRepo, *args: Any, **kw: Any) -> None:
        if kw.get("status") == "applied":
            raise RuntimeError("the applied record did not land")
        await upsert(self, *args, **kw)

    result = scip_apply.CodeScipApplyResult()
    with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
        patch.setattr(CodeRepo, "upsert_scip_batch", unrecorded)
        patch.setattr(store_base, "_now", lambda: _ago(120))
        patch.setattr(scip_apply, "naive_utc_now_seconds", lambda: _ago(120))
        await scip_apply._run(result)
    assert result.batches_failed == 1
    assert await repo.get_state(org, ns, "scip_commit_ts") == C1  # the move landed
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "pending"
    reparted = ScipDelta(commit=C1, files=[_symbol_file(other, "b")])
    await _stage(repo, org, ns, reparted, producer="scip-typescript", batch=batch)

    async def held(*_args: Any, **_kw: Any) -> bool:
        if second == "fails":
            raise RuntimeError("the move did not land")
        return False

    result = scip_apply.CodeScipApplyResult()
    with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
        patch.setattr(scip_apply, "_publish", held)
        patch.setattr(store_base, "_now", lambda: _ago(90))
        await scip_apply._run(result)
    assert await _names(repo, org, ns, other) == {"b"}
    assert await repo.scip_stale_paths(org, ns, [other]) == {other}
    if second == "fails":
        assert result.batches_failed == 1
        assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "failed"
        marks = await repo.scip_stale_marks(org, ns, "typescript", value=C1)
        assert marks == {TS, other}
        return
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await repo.scip_stale_paths(org, ns, [TS, other]) == {TS}


@pytest.mark.asyncio
async def test_a_batch_s_id_taken_by_another_tier_leaves_the_first_tier_s_files_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A TypeScript batch applies `web/app.ts` and is held before its move. The uploader
    then sends a Python index under the same ID, as the release before's
    `code.scip_ingest` takes one, which applies and moves the Python watermark, and the
    batch's record is applied, the Python producer's. The TypeScript key still names the
    ID: that record is not its attempt's, whose parts are gone, so the next TypeScript
    batch, of `web/b.ts`, marks `web/app.ts` stale before it moves the TypeScript
    watermark past its rows."""
    org, ns = unique_org("scip-ts-retiered"), "code-ts-retiered"
    other = "web/b.ts"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, other, PY], _ago(180))
    first = ScipDelta(commit=C1, files=[_symbol_file(TS, "app")])
    batch = await _stage(repo, org, ns, first, producer="scip-typescript")

    async def held(*_args: Any, **_kw: Any) -> bool:
        return False

    with monkeypatch.context() as patch:
        patch.setattr(scip_apply, "_publish", held)
        await _apply_uploads(org, monkeypatch, _ago(120))
    assert await _names(repo, org, ns, TS) == {"app"}
    python = ScipDelta(commit=C1, files=[_symbol_file(PY, "run")])
    await _stage(repo, org, ns, python, producer="scip-python", batch=batch)
    await _apply_uploads(org, monkeypatch, _ago(90))
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await repo.get_state(org, ns, "scip_commit_py") == C1
    later = ScipDelta(commit=C2, files=[_symbol_file(other, "b")])
    await _stage(repo, org, ns, later, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, "scip_commit_ts") == C2
    assert await repo.scip_stale_paths(org, ns, [TS, other]) == {TS}


@pytest.mark.asyncio
async def test_a_batch_that_deletes_a_file_a_later_commit_restored_keeps_its_rows_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` deletes `web/app.ts` and `b` restores it, as the fast tier indexed it. The batch
    of `a` applies after the build of `base`, which `a` follows: its deletion would leave
    the file with no compiler row, reading current. The rows stay, marked at `a`, until
    the build of `b` applies the file."""
    root = tmp_path / "mirror"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    c: dict[str, str] = {}
    for name in ("base", "a", "b"):
        if name == "a":
            (root / TS).unlink()
        else:
            (root / TS).parent.mkdir(parents=True, exist_ok=True)
            (root / TS).write_text(f"// {name}\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", name)
        c[name] = _git(root, "rev-parse", "HEAD")
    org, ns = unique_org("scip-ts-restored"), "code-ts-restored"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    blob = {name: {TS: _git(root, "rev-parse", f"{c[name]}:{TS}")} for name in ("base", "b")}
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["base"], blob["base"])
    base = ScipDelta(commit=c["base"], files=[_symbol_file(TS, "base.f")])
    await _stage(repo, org, ns, base, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(150))
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(100), c["b"], blob["b"])
    await _stage(
        repo, org, ns, ScipDelta(commit=c["a"], deleted_files=[TS]), producer="scip-typescript"
    )
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert await _names(repo, org, ns, TS) == {"base.f"}
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}
    marks = await repo.scip_stale_marks(org, ns, "typescript", value=f"revision:{c['a']}")
    assert marks == {TS}
    restored = ScipDelta(commit=c["b"], files=[_symbol_file(TS, "b.f")])
    await _stage(repo, org, ns, restored, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert await _names(repo, org, ns, TS) == {"b.f"}
    assert await repo.scip_stale_paths(org, ns, [TS]) == set()


@pytest.mark.asyncio
async def test_a_deletion_whose_restored_read_fails_waits_and_retires_no_row(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """As above, `a` deletes `web/app.ts`, `b` restores it and the fast tier indexed the
    restoration, but the mirror's read of the file's blob at `a` fails once while `a`'s
    batch applies. The batch waits for a read that works, its watermark unmoved and the
    file's rows kept; the next pass reads the restoration and keeps them, marked at `a`:
    retired, the file would read current with no row a later mark could find."""
    from server.code.app.index import gitrepo

    root = tmp_path / "mirror"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    c: dict[str, str] = {}
    for name in ("base", "a", "b"):
        if name == "a":
            (root / TS).unlink()
        else:
            (root / TS).parent.mkdir(parents=True, exist_ok=True)
            (root / TS).write_text(f"// {name}\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", name)
        c[name] = _git(root, "rev-parse", "HEAD")
    org, ns = unique_org("scip-ts-restored-unread"), "code-ts-restored-unread"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    blob = {name: {TS: _git(root, "rev-parse", f"{c[name]}:{TS}")} for name in ("base", "b")}
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["base"], blob["base"])
    base = ScipDelta(commit=c["base"], files=[_symbol_file(TS, "base.f")])
    await _stage(repo, org, ns, base, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(150))
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(100), c["b"], blob["b"])
    await _stage(
        repo, org, ns, ScipDelta(commit=c["a"], deleted_files=[TS]), producer="scip-typescript"
    )
    blob_ids_at = gitrepo.blob_ids_at
    failures = [gitrepo.GitError("git cat-file rc=128")]

    async def fails_once(*args: Any, **kw: Any) -> dict[str, dict[str, str]]:
        if failures:
            raise failures.pop()
        return await blob_ids_at(*args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(gitrepo, "blob_ids_at", fails_once)
        await _apply_uploads(org, monkeypatch, _ago(60))
    assert not failures
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["base"]
    assert await _names(repo, org, ns, TS) == {"base.f"}
    await _apply_uploads(org, monkeypatch, _ago(50))
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert await _names(repo, org, ns, TS) == {"base.f"}
    marks = await repo.scip_stale_marks(org, ns, "typescript", value=f"revision:{c['a']}")
    assert marks == {TS}


@pytest.mark.asyncio
async def test_a_go_deletion_of_a_name_that_is_not_utf8_leaves_the_file_it_decodes_to(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The tree holds `svc/m\\xff/x.go` and `svc/m\\ufffd/x.go`, and the window deletes only
    the first, which is not UTF-8. Decoded with a replacement character it spells the
    second, so retiring the window's deletions removed the live file's only symbol. No
    tier holds a row under a name that is not UTF-8: the deletion retires nothing. Each
    name is staged in the index alone, with no file on disk: a filesystem may refuse a name
    that is not UTF-8 (APFS does)."""
    root = tmp_path / "mirror"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (tmp_path / "x.go").write_text("package m\n")
    blob = _git(root, "hash-object", "-w", str(tmp_path / "x.go"))
    raw, valid = os.fsdecode(b"svc/m\xff/x.go"), "svc/m\ufffd/x.go"
    for name in (raw, valid):
        _git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
    _git(root, "commit", "-q", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    _git(root, "update-index", "--force-remove", raw)
    _git(root, "commit", "-q", "-m", "delete the name that is not UTF-8")
    target = _git(root, "rev-parse", "HEAD")
    org, ns = unique_org("scip-go-raw-name"), "code-go-raw-name"
    cfg = _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [valid], _ago(180), target, {valid: blob})
    published = ScipDelta(commit=target, files=[_symbol_file(valid, "m.X")])
    await apply_delta(repo, org, ns, published, tier="go")
    assert await _names(repo, org, ns, valid) == {"m.X"}
    assert await go_worker._retire_deleted(repo, cfg, base, target) is True
    assert await _names(repo, org, ns, valid) == {"m.X"}


@pytest.mark.asyncio
async def test_a_late_batch_applies_the_files_no_later_build_wrote(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Each upload names the commit before it as its base, and `b`'s, of the window from
    `a`, applies before `a`'s, of the window from `base`, as a producer's jobs can finish
    out of order. `b`'s build wrote `web/b.ts` and skipped `web/late.ts`, which `b` added,
    so `a`'s batch applies `web/app.ts`, which `a` changed, and `web/new.ts`, which it
    added, and `web/b.ts`, which it does not list, keeps the rows `b`'s build wrote for its
    bytes. Its move takes the watermark back to `a`, and `web/late.ts`, absent at `a`,
    keeps the mark `b`'s build left. `b`'s build, which skipped a file, records no base, so
    the window from `a` to `b` is read, but its tree holds no `package.json`, so the file
    `b` added moves no export and marks no file `a`'s batch wrote."""
    other, added, skipped = "web/b.ts", "web/new.ts", "web/late.ts"
    root = tmp_path / "mirror"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    c: dict[str, str] = {}
    for name, paths in (("base", [TS, other]), ("a", [TS, added]), ("b", [other, skipped])):
        for path in paths:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(f"// {name}\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", name)
        c[name] = _git(root, "rev-parse", "HEAD")
    org, ns = unique_org("scip-ts-chained"), "code-ts-chained"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [TS, other, added, skipped]
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["b"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(TS, "app"), _symbol_file(other, "b")])
    await _stage(repo, org, ns, seeded, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(150))
    files = [_symbol_file(other, "b.b")]
    later = ScipDelta(commit=c["b"], base=c["a"], files=files, skipped_files=[skipped])
    await _stage(repo, org, ns, later, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(120))
    files = [_symbol_file(TS, "app.a"), _symbol_file(added, "new.a")]
    batch = await _stage(
        repo,
        org,
        ns,
        ScipDelta(commit=c["a"], base=c["base"], files=files),
        producer="scip-typescript",
    )
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    names = {p: await _names(repo, org, ns, p) for p in paths}
    assert names == {TS: {"app.a"}, other: {"b.b"}, added: {"new.a"}, skipped: set()}
    assert await repo.scip_stale_paths(org, ns, paths) == {skipped}
    assert await repo.scip_stale_marks(org, ns, "typescript") == {skipped}


class _Link(str):
    """A symbolic link's target, which `_commits` writes at its path in place of a file."""


def _commits(root: Path, steps: list[tuple[str, Mapping[str, str | None]]]) -> dict[str, str]:
    """A mirror at `root` whose `main` runs `steps`, each a commit's name and the files it
    writes, by path and text, or deletes, where the text is None, or links, where it is a
    `_Link`. Returns the commits by name."""
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    commits: dict[str, str] = {}
    for name, files in steps:
        for path, text in files.items():
            if text is None:
                (root / path).unlink()
                continue
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            if isinstance(text, _Link):
                (root / path).unlink(missing_ok=True)
                (root / path).symlink_to(text)
                continue
            (root / path).write_text(text)
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "--allow-empty", "-m", name)
        commits[name] = _git(root, "rev-parse", "HEAD")
    return commits


def _behind(root: Path, tip: str) -> Path:
    """A bare mirror beside the one at `root` whose `main` ends at `tip`: it holds no
    commit after it, as a mirror a fetch behind an upload."""
    behind = root.parent / f"behind-{tip[:12]}.git"
    _git(root.parent, "clone", "-q", "--bare", "--no-local", str(root), str(behind))
    _git(behind, "update-ref", "refs/heads/main", tip)
    _git(behind, "reflog", "expire", "--expire=now", "--all")
    _git(behind, "gc", "-q", "--prune=now")
    return behind


async def _stage_and_apply(
    repo: CodeRepo,
    org: str,
    ns: str,
    monkeypatch: pytest.MonkeyPatch,
    delta: ScipDelta,
    ago: int,
) -> None:
    await _stage(repo, org, ns, delta, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(ago))


@pytest.mark.asyncio
@pytest.mark.parametrize("unread", ["", "seed", "commit"], ids=lambda u: f"{u or 'none'}-unread")
async def test_a_batch_past_a_window_that_changed_a_config_marks_the_files_it_does_not_list(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, unread: str
) -> None:
    """`a` changes only `web/tsconfig.json`, so `web/app.ts`, whose bytes stay, calls
    `lib.g` from `a` on; `b` changes only another project's file. The batch of `b`, built
    from `a`, applies before the one of `a`: the window between, which no batch applied,
    lists the config alone. The config may move the rows of any file of the tier, so `b`'s
    move marks each one it does not list, `web/app.ts` and `lib/c.ts`, with that window.
    The batch of `a`, late, applies `web/app.ts` with the call, and ends the mark of
    `lib/c.ts`, which its build over that window left as it was. `web/ahead.ts`, whose
    fast-tier row holds bytes of a commit no mirror here holds, starts with a revision mark,
    which `b`'s move replaces with a mark at `b`: the batch of `a` does not name it, and the
    mark stands. Where the seed applied with no mirror here, every file starts with a
    revision mark, and `b`'s move, whose read ties `web/app.ts` and `lib/c.ts` to `base`,
    gives them the window's mark, as before. Where the mirror here has not fetched `b`, it
    still holds the window between, and the files take the same marks."""
    other, third, ahead, config = "pkg/b.ts", "lib/c.ts", "web/ahead.ts", "web/tsconfig.json"
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            (
                "base",
                {
                    TS: "f()\n",
                    other: "// base\n",
                    third: "// c\n",
                    ahead: "// ahead\n",
                    config: '{"compilerOptions": {}}\n',
                },
            ),
            ("a", {config: '{"compilerOptions": {"paths": {"lib": ["lib"]}}}\n'}),
            ("b", {other: "// b\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-config-gap"), "code-ts-config-gap"
    seeds_at = tmp_path / "no-mirror-here" if unread == "seed" else root / ".git"
    _entry(monkeypatch, org, ns, str(seeds_at))
    repo = await _repo()
    paths = [TS, other, third]
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["b"], blobs)
    _fast_tier_writes(ch_client, org, ns, [ahead], _ago(180), "e" * 40, {ahead: "e" * 40})
    paths.append(ahead)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in paths])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 150)
    revision = f"revision:{c['base']}"
    marked = set(paths) if unread == "seed" else {other, ahead}
    assert await repo.scip_stale_marks(org, ns, "typescript", value=revision) == marked
    behind = _behind(root, c["a"]) if unread == "commit" else root / ".git"
    _entry(monkeypatch, org, ns, str(behind))
    later = ScipDelta(commit=c["b"], base=c["a"], files=[_symbol_file(other, "b.b")])
    await _stage_and_apply(repo, org, ns, monkeypatch, later, 120)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["b"]
    assert await repo.scip_stale_paths(org, ns, paths) == {TS, third, ahead}
    window = f"window:{c['base']}..{c['a']}"
    assert await repo.scip_stale_marks(org, ns, "typescript", value=window) == {TS, third}
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["b"]) == {ahead}
    _entry(monkeypatch, org, ns, str(root / ".git"))
    call = ScipEdge(from_qualified_name=TS, to_qualified_name="lib.g", line=1)
    caller = ScipFile(path=TS, symbols=_symbol_file(TS, TS).symbols, edges=[call])
    built = ScipDelta(commit=c["a"], base=c["base"], files=[caller])
    await _stage_and_apply(repo, org, ns, monkeypatch, built, 60)
    assert len(await repo.live_edges_for_path(org, ns, TS, "scip")) == 1
    assert await repo.scip_stale_marks(org, ns, "typescript") == {ahead}
    assert await repo.scip_stale_paths(org, ns, paths) == {ahead}


@pytest.mark.asyncio
async def test_a_batch_after_a_late_move_back_marks_the_files_the_late_batch_built_past_a_config(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` changes `web/tsconfig.json`, `b` puts it back and changes `web/z.ts`, `c` changes
    `web/y.ts`. The batches of `b` and `a` are both built from `base`; `b`'s applies first,
    its build seeing no config change, then `a`'s, late, which rebuilds `web/x.ts` under its
    config, moves the watermark back to `a` and keeps `b`. The batch of `c`, built from `b`,
    finds the config changed between the watermark's commit and its base: `web/x.ts` holds
    the rows the late batch built before that change and is marked with that window, while
    `web/z.ts`, `b`'s build's, and `web/y.ts`, built before `a`, are not."""
    x, y, z, config = "web/x.ts", "web/y.ts", "web/z.ts", "web/tsconfig.json"
    root = tmp_path / "mirror"
    strict = '{"compilerOptions": {"strict": true}}\n'
    c = _commits(
        root,
        [
            ("base", {x: "// x\n", y: "// base\n", z: "// base\n", config: "{}\n"}),
            ("a", {config: strict}),
            ("b", {config: "{}\n", z: "// b\n"}),
            ("c", {y: "// c\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-kept-config"), "code-ts-kept-config"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [x, y, z]
    blobs = {p: _git(root, "rev-parse", f"{c['c']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["c"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, "base") for p in paths])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    for name, base, files, ago in (
        ("b", "base", [z], 150),
        ("a", "base", [x], 120),
        ("c", "b", [y], 90),
    ):
        delta = ScipDelta(
            commit=c[name], base=c[base], files=[_symbol_file(p, name) for p in files]
        )
        await _stage_and_apply(repo, org, ns, monkeypatch, delta, ago)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["c"]
    window = f"window:{c['a']}..{c['b']}"
    assert await repo.scip_stale_marks(org, ns, "typescript", value=window) == {x}
    assert await repo.scip_stale_marks(org, ns, "typescript") == {x}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("producer", "x", "z", "config"),
    [
        ("scip-typescript", "web/x.ts", "web/z.ts", "web/tsconfig.json"),
        ("go", "m/x.go", "m/z.go", "m/go.mod"),
        ("scip-python", "pkg/x.py", "pkg/z.py", "pyrightconfig.json"),
        ("scip-clang", "src/x.cc", "src/z.cc", "CMakeLists.txt"),
    ],
    ids=["typescript", "go", "python", "clang"],
)
async def test_a_late_batch_marks_a_file_it_built_past_a_config_its_later_commit_put_back(
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    producer: str,
    x: str,
    z: str,
    config: str,
) -> None:
    """`a` changes only the tier's build config, which resolves `x`'s import to `lib.g`, and
    `b` puts the config back and changes `z`. The batch of `b`, built from `base`, applies
    first and omits `x`, whose rows its build found unchanged; the late batch of `a` then
    writes `x`'s call to `lib.g`, which no later build wrote, and moves the watermark back
    to `a`, keeping `b`. The fast tier holds `b`, whose bytes of `x` are `a`'s too, but the
    window from `a` to `b` changed the config, which can move the file's rows: the late
    batch marks `x` with that window, as the batch built from `b` would, and the file
    reads stale before any batch past `a` applies. A Go batch's move also marks `z`, the
    module's file it does not list, as the window to its commit changed the module's
    `go.mod` (`_mark_unbuilt_modules`)."""
    root = tmp_path / "mirror"
    remapped = {
        "web/tsconfig.json": '{"compilerOptions": {"paths": {"lib": ["lib"]}}}\n',
        "m/go.mod": "module m\n\nreplace lib => ./lib\n",
        "pyrightconfig.json": '{"extraPaths": ["lib"]}\n',
        "CMakeLists.txt": "include_directories(lib)\n",
    }[config]
    plain = {"m/go.mod": "module m\n"}.get(config, "{}\n")
    c = _commits(
        root,
        [
            ("base", {x: "f()\n", z: "// base\n", config: plain}),
            ("a", {config: remapped}),
            ("b", {config: plain, z: "// b\n"}),
        ],
    )
    tier = scip_apply.tier_for(producer)
    key = scip_apply.watermark_key_for(producer)
    org, ns = unique_org(f"scip-{tier}-late-config"), f"code-{tier}-late-config"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [x, z]
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["b"], blobs)

    async def apply(delta: ScipDelta, ago: int) -> None:
        await _stage(repo, org, ns, delta, producer=producer)
        await _apply_uploads(org, monkeypatch, _ago(ago))

    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(x, "x.f"), _symbol_file(z, "z")])
    await apply(seeded, 170)
    await apply(ScipDelta(commit=c["b"], base=c["base"], files=[_symbol_file(z, "z.b")]), 150)
    assert await repo.scip_stale_paths(org, ns, paths) == set()
    call = ScipEdge(from_qualified_name="x.f", to_qualified_name="lib.g", line=1)
    caller = ScipFile(path=x, symbols=_symbol_file(x, "x.f").symbols, edges=[call])
    await apply(ScipDelta(commit=c["a"], base=c["base"], files=[caller]), 120)
    assert await repo.get_state(org, ns, key) == c["a"]
    assert len(await repo.live_edges_for_path(org, ns, x, "scip")) == 1
    assert await repo.scip_stale_paths(org, ns, paths) == ({x, z} if tier == "go" else {x})
    window = f"window:{c['a']}..{c['b']}"
    assert await repo.scip_stale_marks(org, ns, tier, value=window) == {x}


@pytest.mark.asyncio
async def test_a_late_go_batch_marks_no_file_outside_a_workspace_its_window_changed(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` edits `lib/x.go` in the module `lib`, and `b` changes only `svc/go.work`, the
    workspace of the modules below `svc`. The batch of `svc/m` at `b`, built from `base`,
    applies first; the late batch of the module `lib` at `a` then writes `lib/x.go`, which
    no later build wrote. A workspace file reaches only the modules in its directory or
    below, so the window from `a` to `b` leaves `lib/x.go` unmarked and current, and the
    batch's move marks `svc/m/y.go`, the file of a module the window's `go.work` reaches
    that the batch does not list (`_mark_unbuilt_modules`)."""
    x, y, work = "lib/x.go", "svc/m/y.go", "svc/go.work"
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            (
                "base",
                {
                    "lib/go.mod": "module lib\n",
                    x: "package lib\n",
                    "svc/m/go.mod": "module m\n",
                    y: "package m\n",
                    work: "go 1.22\n\nuse ./m\n",
                },
            ),
            ("a", {x: "package lib\n\n// a\n"}),
            ("b", {work: "go 1.23\n\nuse ./m\n"}),
        ],
    )
    org, ns = unique_org("scip-go-late-work"), "code-go-late-work"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [x, y]
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["b"], blobs)

    async def apply(delta: ScipDelta, ago: int) -> None:
        await _stage(repo, org, ns, delta, producer="go")
        await _apply_uploads(org, monkeypatch, _ago(ago))

    await apply(ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in paths]), 170)
    await apply(ScipDelta(commit=c["b"], base=c["base"], files=[_symbol_file(y, "y.b")]), 150)
    await apply(ScipDelta(commit=c["a"], base=c["base"], files=[_symbol_file(x, "x.a")]), 120)
    assert await repo.get_state(org, ns, "scip_commit_go") == c["a"]
    assert await _names(repo, org, ns, x) == {"x.a"}
    window = f"window:{c['a']}..{c['b']}"
    assert await repo.scip_stale_marks(org, ns, "go", value=window) == set()
    assert await repo.scip_stale_paths(org, ns, paths) == {y}


@pytest.mark.asyncio
async def test_a_late_go_batch_marks_no_file_of_a_module_above_a_workspace_its_window_changed(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` edits `svc/x.go`, a file of the root module, and `b` changes only `svc/go.work`,
    the workspace of the module `svc/m`. The batch of `svc/m` at `b`, built from `base`,
    applies first; the late batch of the root module at `a` then writes `svc/x.go`, which
    no later build wrote. The file is below the workspace's directory, but its module's
    build reads no `go.work` there, so the window from `a` to `b` leaves it unmarked and
    current, as the window of a batch that is not late does; `svc/m/y.go`, which the later
    build wrote, is left and marked."""
    x, y, work = "svc/x.go", "svc/m/y.go", "svc/go.work"
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            (
                "base",
                {
                    "go.mod": "module root\n",
                    x: "package svc\n",
                    "svc/m/go.mod": "module m\n",
                    y: "package m\n",
                    work: "go 1.22\n\nuse ./m\n",
                },
            ),
            ("a", {x: "package svc\n\n// a\n"}),
            ("b", {work: "go 1.23\n\nuse ./m\n"}),
        ],
    )
    org, ns = unique_org("scip-go-late-root"), "code-go-late-root"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [x, y]
    manifests = ["go.mod", "svc/m/go.mod", work]
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in [*paths, *manifests]}
    _fast_tier_writes(ch_client, org, ns, [*paths, *manifests], _ago(180), c["b"], blobs)

    async def apply(delta: ScipDelta, ago: int) -> None:
        await _stage(repo, org, ns, delta, producer="go")
        await _apply_uploads(org, monkeypatch, _ago(ago))

    await apply(ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in paths]), 170)
    await apply(ScipDelta(commit=c["b"], base=c["base"], files=[_symbol_file(y, "y.b")]), 150)
    await apply(ScipDelta(commit=c["a"], base=c["base"], files=[_symbol_file(x, "x.a")]), 120)
    assert await repo.get_state(org, ns, "scip_commit_go") == c["a"]
    assert await _names(repo, org, ns, x) == {"x.a"}
    assert await repo.scip_stale_paths(org, ns, paths) == {y}


@pytest.mark.asyncio
async def test_a_go_batch_past_a_window_that_changed_a_go_work_marks_only_its_modules_files(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` changes only `svc/go.work`, the workspace of the module `svc/m`; `b` edits
    `lib/l.go`. The batch of `lib` at `b`, built from `a`, applies past the window from
    `base` to `a`, which no batch applied. That window's `go.work` reaches the files of the
    modules in `svc` or below it, so the batch marks `svc/m/y.go`, and leaves `svc/x.go`, a
    file of the root module, whose build reads no `go.work` in `svc`."""
    x, y, lib, work = "svc/x.go", "svc/m/y.go", "lib/l.go", "svc/go.work"
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            (
                "base",
                {
                    "go.mod": "module root\n",
                    x: "package svc\n",
                    "svc/m/go.mod": "module m\n",
                    y: "package m\n",
                    work: "go 1.22\n\nuse ./m\n",
                    "lib/go.mod": "module lib\n",
                    lib: "package lib\n",
                },
            ),
            ("a", {work: "go 1.23\n\nuse ./m\n"}),
            ("b", {lib: "package lib\n\n// b\n"}),
        ],
    )
    org, ns = unique_org("scip-go-work-window"), "code-go-work-window"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [x, y, lib]
    manifests = ["go.mod", "svc/m/go.mod", "lib/go.mod", work]
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in [*paths, *manifests]}
    _fast_tier_writes(ch_client, org, ns, [*paths, *manifests], _ago(180), c["b"], blobs)

    async def apply(delta: ScipDelta, ago: int) -> None:
        await _stage(repo, org, ns, delta, producer="go")
        await _apply_uploads(org, monkeypatch, _ago(ago))

    await apply(ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in paths]), 170)
    await apply(ScipDelta(commit=c["b"], base=c["a"], files=[_symbol_file(lib, "l.b")]), 150)
    assert await repo.get_state(org, ns, "scip_commit_go") == c["b"]
    assert await repo.scip_stale_marks(org, ns, "go", paths=[x, y]) == {y}
    assert await repo.scip_stale_paths(org, ns, [x, y]) == {y}


@pytest.mark.asyncio
async def test_a_go_batch_past_a_go_mod_change_marks_the_files_of_its_workspace_siblings(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A root `go.work` uses `./a` and `./b`, which both require `example.com/dep`, and
    `b/y.go` calls into it; `lib` is a module of no workspace. `a` bumps only `a/go.mod`,
    and `b` edits `lib/l.go`. The batch of `lib` at `b`, built from `a`, applies past the
    window from `base` to `a`: the workspace's MVS reads `a/go.mod` for `b` too, so the
    batch marks `b/y.go` as well as `a/x.go` with the unbuilt window's mark
    (`window_unbuilt`), which its marks of the files it does not list
    (`_mark_unbuilt_modules`) leave standing, and leaves `lib/l.go`, which it lists."""
    x, y, lib = "a/x.go", "b/y.go", "lib/l.go"
    root = tmp_path / "mirror"
    files = {
        "go.work": "go 1.22\n\nuse (\n\t./a\n\t./b\n)\n",
        "a/go.mod": "module example.com/a\n\nrequire example.com/dep v1.0.0\n",
        x: "package a\n",
        "b/go.mod": "module example.com/b\n\nrequire example.com/dep v1.0.0\n",
        y: "package b\n",
        "lib/go.mod": "module lib\n",
        lib: "package lib\n",
    }
    bump = "module example.com/a\n\nrequire example.com/dep v1.1.0\n"
    c = _commits(root, [("base", files), ("a", {"a/go.mod": bump}), ("b", {lib: "// b\n"})])
    org, ns = unique_org("scip-go-work-sibling"), "code-go-work-sibling"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [x, y, lib]
    manifests = ["go.work", "a/go.mod", "b/go.mod", "lib/go.mod"]
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in [*paths, *manifests]}
    _fast_tier_writes(ch_client, org, ns, [*paths, *manifests], _ago(180), c["b"], blobs)

    async def apply(delta: ScipDelta, ago: int) -> None:
        await _stage(repo, org, ns, delta, producer="go")
        await _apply_uploads(org, monkeypatch, _ago(ago))

    await apply(ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in paths]), 170)
    await apply(ScipDelta(commit=c["b"], base=c["a"], files=[_symbol_file(lib, "l.b")]), 150)
    assert await repo.get_state(org, ns, "scip_commit_go") == c["b"]
    assert await repo.scip_stale_marks(org, ns, "go", paths=paths) == {x, y}
    window = f"window:{c['base']}..{c['a']}"
    assert await repo.scip_stale_marks(org, ns, "go", value=window) == {x, y}
    assert await repo.scip_stale_paths(org, ns, paths) == {x, y}


@pytest.mark.asyncio
async def test_a_late_batch_marks_no_window_the_later_build_from_its_commit_covered(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` edits `web/x.ts`, `b` bumps the version in `api/package.json` and `c` changes
    `web/z.ts`. The batch of `b`, built from `a`, applies first: its build over that window
    lists no TypeScript file, and its move records `a` as its base. The late batch of `a`
    then writes `web/x.ts`. The window from `a` to `b` changed a `.json` file, which can
    reach any file, but the build of `b` ran over exactly that window and left the file's
    rows as `a`'s build wrote them: the batch marks none, and its move keeps `a` as the
    later build's base beside `b`. The batch of `c`, built from `b`, finds the watermark at
    `a` and the kept `b`, whose build ran from `a`, so it reads every file against `b`'s
    commit alone and marks none either."""
    x, z, manifest = "web/x.ts", "web/z.ts", "api/package.json"
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            ("base", {x: "f()\n", z: "// base\n", manifest: '{"version": "1.0.0"}\n'}),
            ("a", {x: "g()\n"}),
            ("b", {manifest: '{"version": "1.0.1"}\n'}),
            ("c", {z: "// c\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-late-covered"), "code-ts-late-covered"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()

    def blobs(name: str, files: list[str]) -> dict[str, str]:
        return {p: _git(root, "rev-parse", f"{c[name]}:{p}") for p in files}

    async def bases() -> tuple[str, str]:
        entry = await repo.get_state_entry(org, ns, "scip_commit_ts") or {}
        return moved_bases_of(entry.get("detail"))

    _fast_tier_writes(ch_client, org, ns, [x, z], _ago(180), c["b"], blobs("b", [x, z]))
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(x, "x"), _symbol_file(z, "z")])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    await _stage_and_apply(repo, org, ns, monkeypatch, ScipDelta(commit=c["b"], base=c["a"]), 150)
    built = ScipDelta(commit=c["a"], base=c["base"], files=[_symbol_file(x, "x.a")])
    await _stage_and_apply(repo, org, ns, monkeypatch, built, 120)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert await repo.scip_stale_marks(org, ns, "typescript") == set()
    assert await repo.scip_stale_paths(org, ns, [x, z]) == set()
    assert await bases() == (c["base"], c["a"])
    _fast_tier_writes(ch_client, org, ns, [z], _ago(100), c["c"], blobs("c", [z]))
    beyond = ScipDelta(commit=c["c"], base=c["b"], files=[_symbol_file(z, "z.c")])
    await _stage_and_apply(repo, org, ns, monkeypatch, beyond, 90)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["c"]
    assert await repo.scip_stale_marks(org, ns, "typescript") == set()
    assert await repo.scip_stale_paths(org, ns, [x, z]) == set()
    assert await bases() == (c["b"], "")


@pytest.mark.asyncio
async def test_a_late_batch_reads_the_window_for_a_file_the_later_build_from_its_commit_skipped(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`c` edits `web/x.ts` and `l` changes `tsconfig.base.json`. The batch of `l`, built
    from `c`, applies first: its rebuild of every member fails `web`, so it lists
    `web/x.ts` and `web/z.ts` as skipped, marked at `l`, and writes none of their rows, and
    its move records no base, as its build did not list every file its window moved. The
    late batch of `c` then writes `web/x.ts` and reads the window from `c` to `l` as for any
    later build: the config can reach the file, which reads stale, marked with that window
    in place of `l`'s mark, which the apply ends. The batch of `m`, built from `l`, reads
    the file the same way and keeps the mark."""
    x, z, config = "web/x.ts", "web/z.ts", "tsconfig.base.json"
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            ("base", {x: "f()\n", z: "// base\n", config: "{}\n"}),
            ("c", {x: "g()\n"}),
            ("l", {config: '{"compilerOptions": {"strict": true}}\n'}),
            ("m", {z: "// m\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-late-skipped"), "code-ts-late-skipped"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [x, z]
    blobs = {p: _git(root, "rev-parse", f"{c['l']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["l"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(x, "x"), _symbol_file(z, "z")])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    failed = ScipDelta(commit=c["l"], base=c["c"], skipped_files=paths)
    await _stage_and_apply(repo, org, ns, monkeypatch, failed, 150)
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["l"]) == {x, z}
    entry = await repo.get_state_entry(org, ns, "scip_commit_ts") or {}
    assert moved_bases_of(entry.get("detail")) == ("", "")
    built = ScipDelta(commit=c["c"], base=c["base"], files=[_symbol_file(x, "x.c")])
    await _stage_and_apply(repo, org, ns, monkeypatch, built, 120)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["c"]
    assert await _names(repo, org, ns, x) == {"x.c"}
    assert await repo.scip_stale_paths(org, ns, paths) == {x, z}
    window = f"window:{c['c']}..{c['l']}"
    assert await repo.scip_stale_marks(org, ns, "typescript", value=window) == {x}
    beyond = ScipDelta(commit=c["m"], base=c["l"], files=[_symbol_file(z, "z.m")])
    await _stage_and_apply(repo, org, ns, monkeypatch, beyond, 90)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["m"]
    assert await repo.scip_stale_paths(org, ns, paths) == {x}
    assert await repo.scip_stale_marks(org, ns, "typescript", value=window) == {x}


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", [False, True], ids=["go-mod", "linked-go-mod"])
async def test_a_late_go_batch_marks_a_file_of_its_module_a_later_go_mod_change_reaches(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, linked: bool
) -> None:
    """`c` edits `m/x.go` in the module `m`, and `l` changes only `m/go.mod`, or, where
    `m/go.mod` is a link to `m/module.txt`, only `module.txt`. The batch of the module `n`
    at `l`, built from `c`, applies first: a Go batch holds one module's files, and a module
    the producer could not build is in no batch, so its move records no base. The late
    batch of the module `m` at `c` then writes `m/x.go`, which no later build wrote, and
    reads the window from `c` to `l` as for any later build: it changed the module's
    `go.mod`, read through the link, so the file reads stale, marked with that window."""
    x, y, mod = "m/x.go", "n/y.go", "m/go.mod"
    first: dict[str, str] = {mod: "module m\n"}
    bump = {mod: "module m\n\nrequire lib v1.0.0\n"}
    if linked:
        first = {"m/module.txt": "module m\n", mod: _Link("module.txt")}
        bump = {"m/module.txt": "module m\n\nrequire lib v1.0.0\n"}
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            ("base", {**first, x: "package m\n", "n/go.mod": "module n\n", y: "package n\n"}),
            ("c", {x: "package m\n\n// c\n"}),
            ("l", bump),
        ],
    )
    org, ns = unique_org("scip-go-late-mod"), "code-go-late-mod"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [x, y]
    blobs = {p: _git(root, "rev-parse", f"{c['l']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["l"], blobs)

    async def apply(delta: ScipDelta, ago: int) -> None:
        await _stage(repo, org, ns, delta, producer="go")
        await _apply_uploads(org, monkeypatch, _ago(ago))

    await apply(ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in paths]), 170)
    await apply(ScipDelta(commit=c["l"], base=c["c"], files=[_symbol_file(y, "y.l")]), 150)
    entry = await repo.get_state_entry(org, ns, "scip_commit_go") or {}
    assert moved_bases_of(entry.get("detail")) == ("", "")
    await apply(ScipDelta(commit=c["c"], base=c["base"], files=[_symbol_file(x, "x.c")]), 120)
    assert await repo.get_state(org, ns, "scip_commit_go") == c["c"]
    assert await _names(repo, org, ns, x) == {"x.c"}
    assert await repo.scip_stale_paths(org, ns, paths) == {x}
    window = f"window:{c['c']}..{c['l']}"
    assert await repo.scip_stale_marks(org, ns, "go", value=window) == {x}


@pytest.mark.asyncio
async def test_a_go_batch_after_a_late_move_back_reads_a_linked_go_mod_in_both_windows(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`m/go.mod` is a link to `m/module.txt`. `a` edits `m/x.go`, `b` edits `m/z.go`, `c`
    edits only `module.txt` and `d` edits `m/y.go`. The batches of `b` and `a`, both built
    from `base`, apply in that order: `a`'s, late, moves the watermark back to `a` and keeps
    `b`. The batch of `d`, built from `c`, reads the window from the watermark's commit for
    `m/x.go`, which the late batch wrote, and the one from the kept commit for `m/z.go`,
    `b`'s build's: each holds the change of what the link leads to, so each file is marked
    with its window."""
    x, y, z, mod = "m/x.go", "m/y.go", "m/z.go", "m/go.mod"
    root = tmp_path / "mirror"
    first = {"m/module.txt": "module m\n", mod: _Link("module.txt")}
    c = _commits(
        root,
        [
            ("base", {**first, x: "package m\n", y: "package m\n", z: "package m\n"}),
            ("a", {x: "package m\n// a\n"}),
            ("b", {z: "package m\n// b\n"}),
            ("c", {"m/module.txt": "module m\n\nrequire lib v1.0.0\n"}),
            ("d", {y: "package m\n// d\n"}),
        ],
    )
    org, ns = unique_org("scip-go-kept-link"), "code-go-kept-link"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [x, y, z]
    blobs = {p: _git(root, "rev-parse", f"{c['d']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["d"], blobs)

    async def apply(delta: ScipDelta, ago: int) -> None:
        await _stage(repo, org, ns, delta, producer="go")
        await _apply_uploads(org, monkeypatch, _ago(ago))

    await apply(ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in paths]), 170)
    for name, base, path, ago in (("b", "base", z, 150), ("a", "base", x, 130), ("d", "c", y, 110)):
        await apply(ScipDelta(commit=c[name], base=c[base], files=[_symbol_file(path, name)]), ago)
    assert await repo.get_state(org, ns, "scip_commit_go") == c["d"]
    held = await repo.scip_stale_marks(org, ns, "go", value=f"window:{c['a']}..{c['c']}")
    kept = await repo.scip_stale_marks(org, ns, "go", value=f"window:{c['b']}..{c['c']}")
    assert (held, kept) == ({x}, {z})


@pytest.mark.asyncio
async def test_a_batch_from_the_watermark_s_commit_after_a_covered_late_move_marks_none(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`c` edits `web/x.ts`, `l` bumps the version in `api/package.json`, and `m` puts the
    version back and changes `web/z.ts`. The batch of `l`, built from `c`, applies first,
    then the late batch of `c`, which writes `web/x.ts` and moves the watermark back to `c`,
    keeping `l`, whose build ran from `c`. The batch of `m` is built from `c`, the
    watermark's commit: the window from the kept `l` to its base changed a `.json` file, but
    `web/x.ts` holds rows of `c` alone, which hold at `c` and at `l` both, and the window
    from `c` to its base changed nothing, so the batch marks none."""
    x, z, manifest = "web/x.ts", "web/z.ts", "api/package.json"
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            ("base", {x: "f()\n", z: "// base\n", manifest: '{"version": "1.0.0"}\n'}),
            ("c", {x: "g()\n"}),
            ("l", {manifest: '{"version": "1.0.1"}\n'}),
            ("m", {manifest: '{"version": "1.0.0"}\n', z: "// m\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-covered-held"), "code-ts-covered-held"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    blobs = {p: _git(root, "rev-parse", f"{c['m']}:{p}") for p in (x, z)}
    _fast_tier_writes(ch_client, org, ns, [x, z], _ago(180), c["m"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(x, "x"), _symbol_file(z, "z")])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    await _stage_and_apply(repo, org, ns, monkeypatch, ScipDelta(commit=c["l"], base=c["c"]), 150)
    built = ScipDelta(commit=c["c"], base=c["base"], files=[_symbol_file(x, "x.c")])
    await _stage_and_apply(repo, org, ns, monkeypatch, built, 120)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["c"]
    past = ScipDelta(commit=c["m"], base=c["c"], files=[_symbol_file(z, "z.m")])
    await _stage_and_apply(repo, org, ns, monkeypatch, past, 90)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["m"]
    assert await repo.scip_stale_marks(org, ns, "typescript") == set()
    assert await repo.scip_stale_paths(org, ns, [x, z]) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("names", [False, True], ids=["unnamed", "applied"])
async def test_the_batch_of_exactly_the_window_past_a_late_batch_ends_its_window_mark(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, names: bool
) -> None:
    """As in the config case, the batch of `b`, built from `base`, applies first, and the
    late batch of `a` marks `web/x.ts`, which it wrote, with the window `a..b`. A batch of
    `b` built from `a` then holds each file whose rows that window moved: where it does not
    name the file it ends the mark, and where it lists the file, as the next build from `a`
    does, its apply ends it too."""
    x, z, config = "web/x.ts", "web/z.ts", "web/tsconfig.json"
    root = tmp_path / "mirror"
    remapped = '{"compilerOptions": {"paths": {"lib": ["lib"]}}}\n'
    c = _commits(
        root,
        [
            ("base", {x: "f()\n", z: "// base\n", config: "{}\n"}),
            ("a", {config: remapped}),
            ("b", {config: "{}\n", z: "// b\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-late-window-ends"), "code-ts-late-window-ends"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in (x, z)}
    _fast_tier_writes(ch_client, org, ns, [x, z], _ago(180), c["b"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(x, "x.f"), _symbol_file(z, "z")])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    later = ScipDelta(commit=c["b"], base=c["base"], files=[_symbol_file(z, "z.b")])
    await _stage_and_apply(repo, org, ns, monkeypatch, later, 150)
    call = ScipEdge(from_qualified_name="x.f", to_qualified_name="lib.g", line=1)
    caller = ScipFile(path=x, symbols=_symbol_file(x, "x.f").symbols, edges=[call])
    built = ScipDelta(commit=c["a"], base=c["base"], files=[caller])
    await _stage_and_apply(repo, org, ns, monkeypatch, built, 120)
    window = f"window:{c['a']}..{c['b']}"
    assert await repo.scip_stale_marks(org, ns, "typescript", value=window) == {x}
    files = [_symbol_file(z, "z.b"), *([_symbol_file(x, "x.f")] if names else [])]
    rebuilt = ScipDelta(commit=c["b"], base=c["a"], files=files)
    await _stage_and_apply(repo, org, ns, monkeypatch, rebuilt, 90)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["b"]
    assert len(await repo.live_edges_for_path(org, ns, x, "scip")) == (0 if names else 1)
    assert await repo.scip_stale_marks(org, ns, "typescript") == set()
    assert await repo.scip_stale_paths(org, ns, [x, z]) == set()


@pytest.mark.asyncio
async def test_a_late_batch_marks_a_file_it_built_whose_bytes_its_later_commit_put_back(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` adds an import of `lib.g` to `web/x.ts` and `b` takes it out again, so the build
    of `b`, from `base`, applies first and omits the file. The fast tier went from `base` to
    `b` and holds `base`'s row of the file, whose commit `a` contains: nothing ties the row
    to a commit past `a`. The late batch of `a` writes the call, which no later build
    wrote, and marks the file stale at `a`, as the window from `a` to `b` changed its
    bytes."""
    x, z = "web/x.ts", "web/z.ts"
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            ("base", {x: "f()\n", z: "// base\n"}),
            ("a", {x: "import { g } from 'lib'\ng()\n"}),
            ("b", {x: "f()\n", z: "// b\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-late-bytes"), "code-ts-late-bytes"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    for name, path in (("base", x), ("b", z)):
        blob = {path: _git(root, "rev-parse", f"{c[name]}:{path}")}
        _fast_tier_writes(ch_client, org, ns, [path], _ago(180), c[name], blob)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(x, "x.f"), _symbol_file(z, "z")])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    later = ScipDelta(commit=c["b"], base=c["base"], files=[_symbol_file(z, "z.b")])
    await _stage_and_apply(repo, org, ns, monkeypatch, later, 150)
    assert await repo.scip_stale_paths(org, ns, [x, z]) == set()
    call = ScipEdge(from_qualified_name="x.f", to_qualified_name="lib.g", line=1)
    caller = ScipFile(path=x, symbols=_symbol_file(x, "x.f").symbols, edges=[call])
    built = ScipDelta(commit=c["a"], base=c["base"], files=[caller])
    await _stage_and_apply(repo, org, ns, monkeypatch, built, 120)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert len(await repo.live_edges_for_path(org, ns, x, "scip")) == 1
    assert await repo.scip_stale_paths(org, ns, [x, z]) == {x}
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["a"]) == {x}


@pytest.mark.asyncio
async def test_a_late_batch_whose_read_of_the_window_past_its_commit_fails_waits(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """As in the config case, the late batch of `a` writes `web/x.ts`'s call, which no later
    build wrote. Where its read of the window from `a` to `b` times out, it marks the file
    stale at `a` and stays pending, its move not made; the next pass, whose read works,
    applies it and marks the file with the window. Where no mirror here holds `a`, the read
    raises, as the read of the rows a later build wrote does, so the batch fails with its
    files marked; a JVM delta, or one that wrote no file, reads no window."""
    from server.code.app.index import gitrepo
    from server.code.app.index import scip_delta as scip_delta_module

    x, z, config = "web/x.ts", "web/z.ts", "web/tsconfig.json"
    root = tmp_path / "mirror"
    remapped = '{"compilerOptions": {"paths": {"lib": ["lib"]}}}\n'
    c = _commits(
        root,
        [
            ("base", {x: "f()\n", z: "// base\n", config: "{}\n"}),
            ("a", {config: remapped}),
            ("b", {config: "{}\n", z: "// b\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-late-window-unread"), "code-ts-late-window-unread"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in (x, z)}
    _fast_tier_writes(ch_client, org, ns, [x, z], _ago(180), c["b"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(x, "x.f"), _symbol_file(z, "z")])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    later = ScipDelta(commit=c["b"], base=c["base"], files=[_symbol_file(z, "z.b")])
    await _stage_and_apply(repo, org, ns, monkeypatch, later, 150)
    call = ScipEdge(from_qualified_name="x.f", to_qualified_name="lib.g", line=1)
    caller = ScipFile(path=x, symbols=_symbol_file(x, "x.f").symbols, edges=[call])
    batch = await _stage(
        repo,
        org,
        ns,
        ScipDelta(commit=c["a"], base=c["base"], files=[caller]),
        producer="scip-typescript",
    )

    async def timed_out(*_args: Any, **_kw: Any) -> list[str]:
        raise gitrepo.GitTimedOut("git diff timed out")

    result = scip_apply.CodeScipApplyResult()
    with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
        patch.setattr(gitrepo, "diff_name_only", timed_out)
        patch.setattr(store_base, "_now", lambda: _ago(120))
        patch.setattr(scip_apply, "naive_utc_now_seconds", lambda: _ago(120))
        await scip_apply._run(result)
    assert (result.batches_held, result.batches_failed) == (1, 0)
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "pending"
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["b"]
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["a"]) == {x}
    assert await repo.scip_stale_paths(org, ns, [x, z]) == {x}
    await _apply_uploads(org, monkeypatch, _ago(90))
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    window = f"window:{c['a']}..{c['b']}"
    assert await repo.scip_stale_marks(org, ns, "typescript") == {x}
    assert await repo.scip_stale_marks(org, ns, "typescript", value=window) == {x}
    late_unbuilt = scip_delta_module._late_unbuilt
    for tier, written in (("jvm", {JAVA}), ("typescript", set())):
        unbuilt = await late_unbuilt(repo, org, ns, tier, c["a"], c["b"], written)
        assert unbuilt == scip_delta_module.Unbuilt()
    _entry(monkeypatch, org, ns, str(tmp_path / "no-mirror-here"))
    with pytest.raises(RuntimeError, match="no mirror here holds"):
        await late_unbuilt(repo, org, ns, "typescript", c["a"], c["b"], {x})


@pytest.mark.asyncio
async def test_a_batch_past_a_window_that_changed_a_package_json_marks_its_importers_anywhere(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` changes only `pkg/package.json`, whose `exports` an importer in another
    directory resolves through; `b` changes `web/b.ts`. The batch of `b`, built from `a`,
    applies first: it marks `pkg/a.ts` and `web/app.ts`, which it does not list."""
    scoped, other, manifest = "pkg/a.ts", "web/b.ts", "pkg/package.json"
    root = tmp_path / "mirror"
    exports = '{"name": "pkg", "exports": "./a.js"}\n'
    c = _commits(
        root,
        [
            ("base", {scoped: "// a\n", TS: "// app\n", other: "// base\n", manifest: "{}\n"}),
            ("a", {manifest: exports}),
            ("b", {other: "// b\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-manifest-gap"), "code-ts-manifest-gap"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [scoped, TS, other]
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["b"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in paths])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 150)
    later = ScipDelta(commit=c["b"], base=c["a"], files=[_symbol_file(other, "b.b")])
    await _stage_and_apply(repo, org, ns, monkeypatch, later, 120)
    assert await repo.scip_stale_paths(org, ns, paths) == {scoped, TS}


@pytest.mark.asyncio
async def test_a_batch_past_a_window_that_changed_a_member_config_of_any_name_marks_the_files(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The root `tsconfig.json` references the member config `web/build.json` by its path,
    and `a` changes only that config; `b` changes `pkg/b.ts`. The batch of `b`, built from
    `a`, applies first: it marks `web/app.ts`, which it does not list, with the window, as
    a `.json` file of any name can be a project's config."""
    other, member = "pkg/b.ts", "web/build.json"
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            (
                "base",
                {
                    "tsconfig.json": '{"files": [], "references": [{"path": "web/build.json"}]}\n',
                    member: '{"compilerOptions": {}}\n',
                    TS: "f()\n",
                    other: "// base\n",
                },
            ),
            ("a", {member: '{"compilerOptions": {"paths": {"lib": ["lib"]}}}\n'}),
            ("b", {other: "// b\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-member-gap"), "code-ts-member-gap"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [TS, other]
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["b"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in paths])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 150)
    later = ScipDelta(commit=c["b"], base=c["a"], files=[_symbol_file(other, "b.b")])
    await _stage_and_apply(repo, org, ns, monkeypatch, later, 120)
    window = f"window:{c['base']}..{c['a']}"
    assert await repo.scip_stale_marks(org, ns, "typescript", value=window) == {TS}
    assert await repo.scip_stale_paths(org, ns, paths) == {TS}


@pytest.mark.asyncio
async def test_a_window_mark_gives_way_to_a_later_unbuilt_window_s_mark(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` changes only `web/tsconfig.json`, `b` changes `pkg/b.ts`, `c` changes the bytes
    of `lib/c.ts` and `d` changes `pkg/d.ts`. The batch of `b`, built from `a`, marks
    `lib/c.ts` with the window `base..a`; the batch of `d`, built from `c`, finds `lib/c.ts`
    changed in the window `b..c` no batch applied and marks it at `d`. The late batch of
    `a`, which does not name the file, leaves that mark: `lib/c.ts` still holds `base`'s
    rows."""
    other, third, later, config = "pkg/b.ts", "lib/c.ts", "pkg/d.ts", "web/tsconfig.json"
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            (
                "base",
                {
                    TS: "f()\n",
                    other: "// base\n",
                    third: "// c\n",
                    later: "// base\n",
                    config: "{}\n",
                },
            ),
            ("a", {config: '{"compilerOptions": {"strict": true}}\n'}),
            ("b", {other: "// b\n"}),
            ("c", {third: "// c at c\n"}),
            ("d", {later: "// d\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-window-gives"), "code-ts-window-gives"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [TS, other, third, later]

    def blobs(name: str, files: list[str]) -> dict[str, str]:
        return {p: _git(root, "rev-parse", f"{c[name]}:{p}") for p in files}

    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["base"], blobs("base", paths))
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in paths])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    _fast_tier_writes(ch_client, org, ns, [other], _ago(160), c["b"], blobs("b", [other]))
    past = ScipDelta(commit=c["b"], base=c["a"], files=[_symbol_file(other, "b")])
    await _stage_and_apply(repo, org, ns, monkeypatch, past, 150)
    assert third in await repo.scip_stale_marks(
        org, ns, "typescript", value=f"window:{c['base']}..{c['a']}"
    )
    # the fast tier reaches `c` and `d` after the move to `b`
    _fast_tier_writes(ch_client, org, ns, [third], _ago(140), c["c"], blobs("c", [third]))
    _fast_tier_writes(ch_client, org, ns, [later], _ago(135), c["d"], blobs("d", [later]))
    beyond = ScipDelta(commit=c["d"], base=c["c"], files=[_symbol_file(later, "d")])
    await _stage_and_apply(repo, org, ns, monkeypatch, beyond, 120)
    assert third in await repo.scip_stale_marks(org, ns, "typescript", value=c["d"])
    built = ScipDelta(commit=c["a"], base=c["base"], files=[_symbol_file(TS, "app.a")])
    await _stage_and_apply(repo, org, ns, monkeypatch, built, 60)
    assert third in await repo.scip_stale_marks(org, ns, "typescript", value=c["d"])
    assert third in await repo.scip_stale_paths(org, ns, paths)


@pytest.mark.asyncio
async def test_a_batch_past_a_window_that_added_a_file_beside_one_of_its_name_marks_that_one(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` adds `web/view.ts` beside `web/view.tsx`, which a project's `include` then leaves
    out, its bytes kept; `b` changes another project's file and edits `web/view.ts`. The
    batch of `b`, built from `a`, applies first and marks `web/view.tsx`, whose rows `a`'s
    build retires: `b`'s edit of `web/view.ts` added nothing beside it. The late batch of
    `a` retires them and ends the mark, and leaves `web/view.ts`, which `b`'s build wrote,
    marked at `a`."""
    tsx, ts, other = "web/view.tsx", "web/view.ts", "pkg/b.ts"
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            ("base", {tsx: "// tsx\n", other: "// base\n"}),
            ("a", {ts: "// ts\n"}),
            ("b", {other: "// b\n", ts: "// ts b\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-same-name"), "code-ts-same-name"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [tsx, ts, other]
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["b"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(tsx, "v"), _symbol_file(other, "b")])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 150)
    files = [_symbol_file(other, "b.b"), _symbol_file(ts, "v.b")]
    later = ScipDelta(commit=c["b"], base=c["a"], files=files)
    await _stage_and_apply(repo, org, ns, monkeypatch, later, 120)
    assert await repo.scip_stale_paths(org, ns, [tsx, other]) == {tsx}
    built = ScipDelta(
        commit=c["a"], base=c["base"], files=[_symbol_file(ts, "v.ts")], deleted_files=[tsx]
    )
    await _stage_and_apply(repo, org, ns, monkeypatch, built, 60)
    assert await _names(repo, org, ns, tsx) == set()
    assert await _names(repo, org, ns, ts) == {"v.b"}  # `b`'s build wrote it after `a`'s
    assert await repo.scip_stale_marks(org, ns, "typescript") == {ts}


_APP, _APP_OTHER = "packages/app/src/a.ts", "packages/app/src/z.ts"
# a file of `packages/lib` and the one a window moves it to, where the package's `exports`
# (`_LIB_MANIFEST`) can resolve in place of the first: `./dist/index.js` to `src/index.ts`
# before `src/index/index.ts`, and `./dist/api.js` to `src/api.ts` before `api.ts`
# (`scip_ts_paths._source_for`), and `./dist/features/*/index.js` over the entries of
# `src/features/`, a directory of any file, `a` before the move and `b` after it
# (`scip_ts_paths._expand_pattern`)
_LIB_SOURCES = {
    "index": ("packages/lib/src/index.ts", "packages/lib/src/index/index.ts"),
    "other": ("packages/lib/src/api.ts", "packages/lib/api.ts"),
    "entry": ("packages/lib/src/features/a/README.md", "packages/lib/src/features/b/README.md"),
}


def _ts_paths(*paths: str) -> list[str]:
    """Those of `paths` the TypeScript tier owns: another's, as a `README.md`, reads by the
    C++ tier's watermark."""
    return [p for p in paths if owns_path("typescript", p)]


_LIB_MANIFEST = (
    "packages/lib/package.json",
    '{"name": "lib", "exports": {".": "./dist/index.js", "./api": "./dist/api.js",'
    ' "./features/*": "./dist/features/*/index.js"}}\n',
)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", sorted(_LIB_SOURCES))
@pytest.mark.parametrize("window", ["held", "kept", "edited"])
async def test_a_batch_past_a_window_that_moved_an_export_source_marks_every_file(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, window: str, source: str
) -> None:
    """`x` moves `packages/lib/src/index.ts` to `src/index/index.ts`, `packages/lib/src/api.ts`
    to `api.ts`, or the one file of `src/features/a/` to `src/features/b/`, where the
    package's `exports` can resolve in place of the first (`_LIB_SOURCES`), and `y` changes
    `packages/app/src/z.ts`. The watermark is at `b`, and the batch of `y`, built from `x`,
    applies before `x`'s: the window between added and deleted a path an export can
    resolve through, which can move the rows of an importer in any member, so the batch
    marks `packages/app/src/a.ts`, which it does not list, with that window. After a late
    move back to `a`, keeping `b`, the window from the kept commit is read the same way
    for a file no late batch wrote. A window that only edits the file marks that file, if
    it is the tier's, whose bytes it changed, and not its importers."""
    lib, moved_to = _LIB_SOURCES[source]
    if window == "edited":
        move: dict[str, str | None] = {lib: "export const b = 2\n"}
    else:
        move = {lib: None, moved_to: "export const b = 1\n"}
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            (
                "base",
                {
                    lib: "export const b = 1\n",
                    _APP: "import { b } from 'lib'\n",
                    _APP_OTHER: "// base\n",
                    _LIB_MANIFEST[0]: _LIB_MANIFEST[1],
                },
            ),
            ("a", {}),
            ("b", {}),
            ("x", move),
            ("y", {_APP_OTHER: "// y\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-source-moved"), "code-ts-source-moved"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    blobs = {p: _git(root, "rev-parse", f"{c['y']}:{p}") for p in (_APP, _APP_OTHER)}
    _fast_tier_writes(ch_client, org, ns, [_APP, _APP_OTHER], _ago(180), c["y"], blobs)
    paths = _ts_paths(_APP, _APP_OTHER, lib)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in paths])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    await _stage_and_apply(
        repo, org, ns, monkeypatch, ScipDelta(commit=c["b"], base=c["base"]), 160
    )
    edited = {lib} & set(paths)
    if window == "kept":
        late = ScipDelta(commit=c["a"], base=c["base"])
        await _stage_and_apply(repo, org, ns, monkeypatch, late, 150)
        assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    past = ScipDelta(commit=c["y"], base=c["x"], files=[_symbol_file(_APP_OTHER, "z.y")])
    await _stage_and_apply(repo, org, ns, monkeypatch, past, 120)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["y"]
    marked = await repo.scip_stale_marks(org, ns, "typescript", value=f"window:{c['b']}..{c['x']}")
    assert marked == (set() if window == "edited" else {_APP})
    stale = await repo.scip_stale_paths(org, ns, paths)
    assert stale == (edited if window == "edited" else {_APP} | edited)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", sorted(_LIB_SOURCES))
async def test_a_late_batch_marks_a_file_it_built_past_an_export_source_its_later_commit_moved(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str
) -> None:
    """`a` moves `packages/lib/src/index.ts` to `src/index/index.ts`, `packages/lib/src/api.ts`
    to `api.ts`, or the one file of `src/features/a/` to `src/features/b/`
    (`_LIB_SOURCES`), and `b` moves it back and changes `packages/app/src/z.ts`. The batch
    of `b`, built from `base`, applies first and omits `packages/app/src/a.ts`, whose rows
    its build found unchanged; the late batch of `a` then writes the file's import of the
    moved file. The window from `a` to `b` added and deleted a path a package's `exports`
    can resolve through in place of another, so the batch marks the file with that window,
    its bytes unchanged."""
    lib, moved_to = _LIB_SOURCES[source]
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            (
                "base",
                {
                    lib: "export const b = 1\n",
                    _APP: "import { b } from 'lib'\n",
                    _APP_OTHER: "// base\n",
                    _LIB_MANIFEST[0]: _LIB_MANIFEST[1],
                },
            ),
            ("a", {lib: None, moved_to: "export const b = 1\n"}),
            ("b", {moved_to: None, lib: "export const b = 1\n", _APP_OTHER: "// b\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-late-source"), "code-ts-late-source"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = _ts_paths(_APP, _APP_OTHER, lib)
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["b"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in paths])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    later = ScipDelta(commit=c["b"], base=c["base"], files=[_symbol_file(_APP_OTHER, "z.b")])
    await _stage_and_apply(repo, org, ns, monkeypatch, later, 150)
    target = moved_to.removesuffix(".ts").replace("/", ".")
    call = ScipEdge(from_qualified_name=_APP, to_qualified_name=f"{target}::b")
    importer = ScipFile(path=_APP, symbols=_symbol_file(_APP, _APP).symbols, edges=[call])
    built = ScipDelta(commit=c["a"], base=c["base"], files=[importer])
    await _stage_and_apply(repo, org, ns, monkeypatch, built, 120)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert len(await repo.live_edges_for_path(org, ns, _APP, "scip")) == 1
    assert await repo.scip_stale_paths(org, ns, paths) == {_APP}
    window = f"window:{c['a']}..{c['b']}"
    assert await repo.scip_stale_marks(org, ns, "typescript", value=window) == {_APP}


_LIB_API, _LIB_SRC_API = "packages/lib/api.ts", "packages/lib/src/api.ts"
# `packages/lib`, whose `./dist/api.js` takes `src/api.ts` before `api.ts`, and whose
# `src` is a link to `v1`, which holds `api.ts`; `v2` holds only `other.ts`
_LINKED_LIB = {
    _LIB_MANIFEST[0]: _LIB_MANIFEST[1],
    _LIB_API: "export const b = 1\n",
    "packages/lib/v1/api.ts": "export const b = 1\n",
    "packages/lib/v2/other.ts": "export const o = 1\n",
    "packages/lib/src": _Link("v1"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["unbuilt", "late"])
async def test_a_batch_marks_the_importer_past_a_window_that_retargets_a_link_to_a_source(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, window: str
) -> None:
    """Retargeting `packages/lib/src` from `v1` to `v2` moves `./dist/api.js` from
    `src/api.ts` to `api.ts` (`_LINKED_LIB`), though git lists the link as changed, not
    added or deleted. Past a window no build covered that retargets it, the batch of `y`,
    built from `x`, marks `packages/app/src/a.ts`, which it does not list, with that
    window; and where `a` retargets it and `b` retargets it back, the late batch of `a`
    marks the file its build wrote with the window from `a` to `b`."""
    retarget = {"packages/lib/src": _Link("v2")}
    first = {**_LINKED_LIB, _APP: "import { b } from 'lib/api'\n", _APP_OTHER: "// base\n"}
    if window == "unbuilt":
        steps = [("base", first), ("b", {}), ("x", retarget), ("y", {_APP_OTHER: "// y\n"})]
    else:
        back = {"packages/lib/src": _Link("v1"), _APP_OTHER: "// b\n"}
        steps = [("base", first), ("a", retarget), ("b", back)]
    root = tmp_path / "mirror"
    c = _commits(root, steps)
    org, ns = unique_org("scip-ts-relinked"), "code-ts-relinked"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    head = steps[-1][0]
    blobs = {p: _git(root, "rev-parse", f"{c[head]}:{p}") for p in (_APP, _APP_OTHER)}
    _fast_tier_writes(ch_client, org, ns, [_APP, _APP_OTHER], _ago(180), c[head], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in (_APP, _APP_OTHER)])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    if window == "unbuilt":
        moved = ScipDelta(commit=c["b"], base=c["base"])
        await _stage_and_apply(repo, org, ns, monkeypatch, moved, 160)
        past = ScipDelta(commit=c["y"], base=c["x"], files=[_symbol_file(_APP_OTHER, "z.y")])
        await _stage_and_apply(repo, org, ns, monkeypatch, past, 120)
        assert await repo.get_state(org, ns, "scip_commit_ts") == c["y"]
        marked = f"window:{c['b']}..{c['x']}"
    else:
        later = ScipDelta(commit=c["b"], base=c["base"], files=[_symbol_file(_APP_OTHER, "z.b")])
        await _stage_and_apply(repo, org, ns, monkeypatch, later, 150)
        call = ScipEdge(from_qualified_name=_APP, to_qualified_name="packages.lib.api::b")
        importer = ScipFile(path=_APP, symbols=_symbol_file(_APP, _APP).symbols, edges=[call])
        built = ScipDelta(commit=c["a"], base=c["base"], files=[importer])
        await _stage_and_apply(repo, org, ns, monkeypatch, built, 120)
        assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
        marked = f"window:{c['a']}..{c['b']}"
    assert await repo.scip_stale_marks(org, ns, "typescript", value=marked) == {_APP}
    assert await repo.scip_stale_paths(org, ns, [_APP, _APP_OTHER]) == {_APP}


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["unbuilt", "late", "own"])
async def test_a_batch_marks_the_importer_past_a_window_that_changes_a_linked_manifest_s_target(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, window: str
) -> None:
    """`packages/lib/package.json` is a link to `manifest.txt`, and a window changes only
    that file, retargeting `./api` from `./dist/api.js` to `./dist/api2.js`: git lists
    `manifest.txt`, no build input, yet the compiler reads the manifest through the link,
    so the import in `packages/app/src/a.ts` moves. Past a window no build covered that
    changes it, the batch of `y`, built from `x`, marks the importer, which it does not
    list, with that window; and where `a` changes it and `b` changes it back, the late
    batch of `a` marks the file its build wrote with the window from `a` to `b`. Where
    `y` itself changes `manifest.txt` back, the batch's own window puts back what the
    window before it changed, through the link too, and the importer stays current."""
    manifest = '{"name": "lib", "exports": {"./api": "./dist/api.js"}}\n'
    retarget = {"packages/lib/manifest.txt": manifest.replace("api.js", "api2.js")}
    first = {
        "packages/lib/manifest.txt": manifest,
        _LIB_MANIFEST[0]: _Link("manifest.txt"),
        _LIB_API: "export const b = 1\n",
        "packages/lib/api2.ts": "export const b = 2\n",
        _APP: "import { b } from 'lib/api'\n",
        _APP_OTHER: "// base\n",
    }
    back = {"packages/lib/manifest.txt": manifest, _APP_OTHER: "// b\n"}
    if window == "late":
        steps = [("base", first), ("a", retarget), ("b", back)]
    else:
        y = back if window == "own" else {_APP_OTHER: "// y\n"}
        steps = [("base", first), ("b", {}), ("x", retarget), ("y", y)]
    root = tmp_path / "mirror"
    c = _commits(root, steps)
    org, ns = unique_org("scip-ts-linked-manifest"), "code-ts-linked-manifest"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    head = steps[-1][0]
    blobs = {p: _git(root, "rev-parse", f"{c[head]}:{p}") for p in (_APP, _APP_OTHER)}
    _fast_tier_writes(ch_client, org, ns, [_APP, _APP_OTHER], _ago(180), c[head], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in (_APP, _APP_OTHER)])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    if window == "late":
        later = ScipDelta(commit=c["b"], base=c["base"], files=[_symbol_file(_APP_OTHER, "z.b")])
        await _stage_and_apply(repo, org, ns, monkeypatch, later, 150)
        call = ScipEdge(from_qualified_name=_APP, to_qualified_name="packages.lib.api2::b")
        importer = ScipFile(path=_APP, symbols=_symbol_file(_APP, _APP).symbols, edges=[call])
        built = ScipDelta(commit=c["a"], base=c["base"], files=[importer])
        await _stage_and_apply(repo, org, ns, monkeypatch, built, 120)
        assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
        marked = f"window:{c['a']}..{c['b']}"
    else:
        moved = ScipDelta(commit=c["b"], base=c["base"])
        await _stage_and_apply(repo, org, ns, monkeypatch, moved, 160)
        past = ScipDelta(commit=c["y"], base=c["x"], files=[_symbol_file(_APP_OTHER, "z.y")])
        await _stage_and_apply(repo, org, ns, monkeypatch, past, 120)
        assert await repo.get_state(org, ns, "scip_commit_ts") == c["y"]
        marked = f"window:{c['b']}..{c['x']}"
    expected = set() if window == "own" else {_APP}
    assert await repo.scip_stale_marks(org, ns, "typescript", value=marked) == expected
    assert await repo.scip_stale_paths(org, ns, [_APP, _APP_OTHER]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["source", "manifest"])
async def test_a_batch_marks_the_importer_a_window_moved_whose_cause_its_own_window_changes(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cause: str
) -> None:
    """`x` adds `packages/lib/src/api.ts`, which `./dist/api.js` takes in place of
    `api.ts`, or retargets that export in `packages/lib/package.json`, and `y` edits that
    file again, beside `packages/app/src/z.ts` (for the manifest, its `version` alone).
    The batch of `y`, built from `x`, applies with the watermark at `b`: its build covered
    its own window, not the window `b..x`, whose change of that file can move the import
    in `packages/app/src/a.ts`, so the batch marks the importer, and each other file with
    rows it does not list, with that window."""
    manifest = '{"name": "lib", "exports": {"./api": "./dist/api.js"}}\n'
    moved = '{"name": "lib", "exports": {"./api": "./dist/api2.js"}}\n'
    if cause == "source":
        x: dict[str, str | None] = {_LIB_SRC_API: "export const b = 2\n"}
        y: dict[str, str | None] = {_LIB_SRC_API: "export const b = 3\n", _APP_OTHER: "// y\n"}
    else:
        x = {_LIB_MANIFEST[0]: moved}
        y = {_LIB_MANIFEST[0]: moved.replace('"lib",', '"lib", "version": "2",')}
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            (
                "base",
                {
                    _LIB_API: "export const b = 1\n",
                    "packages/lib/api2.ts": "export const b = 9\n",
                    _APP: "import { b } from 'lib/api'\n",
                    _APP_OTHER: "// base\n",
                    _LIB_MANIFEST[0]: manifest,
                },
            ),
            ("a", {}),
            ("b", {}),
            ("x", x),
            ("y", y),
        ],
    )
    org, ns = unique_org("scip-ts-own-again"), "code-ts-own-again"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    blobs = {p: _git(root, "rev-parse", f"{c['y']}:{p}") for p in (_APP, _APP_OTHER)}
    _fast_tier_writes(ch_client, org, ns, [_APP, _APP_OTHER], _ago(180), c["y"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in (_APP, _LIB_API)])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    await _stage_and_apply(
        repo, org, ns, monkeypatch, ScipDelta(commit=c["b"], base=c["base"]), 160
    )
    if cause == "source":
        files = [_symbol_file(_APP_OTHER, "z.y"), _symbol_file(_LIB_SRC_API, "src.api.y")]
    else:  # the harness converts the member whose manifest changed whole
        files = [_symbol_file(_LIB_API, "api.y"), _symbol_file("packages/lib/api2.ts", "api2.y")]
    past = ScipDelta(commit=c["y"], base=c["x"], files=files)
    await _stage_and_apply(repo, org, ns, monkeypatch, past, 120)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["y"]
    window = f"window:{c['b']}..{c['x']}"
    unlisted = {_APP} if cause == "manifest" else {_APP, _LIB_API}
    assert await repo.scip_stale_marks(org, ns, "typescript", value=window) == unlisted
    assert await repo.scip_stale_paths(org, ns, [_APP]) == {_APP}


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["source", "manifest"])
async def test_a_batch_marks_the_importer_another_build_from_its_base_moved(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cause: str
) -> None:
    """`a` deletes `packages/lib/src/api.ts`, so `./dist/api.js` resolves to `api.ts`, or
    retargets that export to `./dist/api2.js`, and `b` adds the file back, beside an edit
    of `packages/app/src/z.ts`, or puts the export back with a `version`. Both are built
    from `base` and apply in order: `a`'s build rebuilt `packages/app/src/a.ts` with its
    call into the moved file, and `b`'s, over a window that moved no alias, does not list
    it. The rows `a`'s build wrote do not hold at `b`, so `b`'s batch marks the importer at
    its commit. Those it left hold at `base`, and no other file is marked, though the way
    back from `a` to `base` changes a file that can move any import."""
    manifest = '{"name": "lib", "exports": {"./api": "./dist/api.js"}}\n'
    base_files = {
        _LIB_API: "export const b = 1\n",
        "packages/lib/api2.ts": "export const b = 9\n",
        _APP: "import { b } from 'lib/api'\n",
        _APP_OTHER: "// base\n",
        _LIB_MANIFEST[0]: manifest,
    }
    if cause == "source":
        base_files[_LIB_SRC_API] = "export const b = 0\n"
        a: dict[str, str | None] = {_LIB_SRC_API: None}
        b: dict[str, str | None] = {_LIB_SRC_API: "export const b = 5\n", _APP_OTHER: "// b\n"}
        target = "packages.lib.api::b"
    else:
        a = {_LIB_MANIFEST[0]: manifest.replace("api.js", "api2.js")}
        b = {_LIB_MANIFEST[0]: manifest.replace('"lib",', '"lib", "version": "2",')}
        target = "packages.lib.api2::b"
    root = tmp_path / "mirror"
    c = _commits(root, [("base", base_files), ("a", a), ("b", b)])
    org, ns = unique_org("scip-ts-two-builds"), "code-ts-two-builds"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in (_APP, _APP_OTHER)}
    _fast_tier_writes(ch_client, org, ns, [_APP, _APP_OTHER], _ago(180), c["b"], blobs)
    seeded_paths = [_APP, _APP_OTHER, _LIB_API] + ([_LIB_SRC_API] if cause == "source" else [])
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in seeded_paths])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    call = ScipEdge(from_qualified_name=_APP, to_qualified_name=target)
    importer = ScipFile(path=_APP, symbols=_symbol_file(_APP, _APP).symbols, edges=[call])
    deleted = [_LIB_SRC_API] if cause == "source" else []
    built_a = ScipDelta(commit=c["a"], base=c["base"], files=[importer], deleted_files=deleted)
    await _stage_and_apply(repo, org, ns, monkeypatch, built_a, 150)
    if cause == "source":  # the files its window changed
        listed = [_symbol_file(_APP_OTHER, "z.b"), _symbol_file(_LIB_SRC_API, "src.api.b")]
    else:  # the member whose manifest changed, whole
        listed = [_symbol_file(_LIB_API, "api.b"), _symbol_file("packages/lib/api2.ts", "api2.b")]
    built_b = ScipDelta(commit=c["b"], base=c["base"], files=listed)
    await _stage_and_apply(repo, org, ns, monkeypatch, built_b, 120)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["b"]
    assert len(await repo.live_edges_for_path(org, ns, _APP, "scip")) == 1
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["b"]) == {_APP}
    assert await repo.scip_stale_marks(org, ns, "typescript") == {_APP}


_GO_X, _GO_Y, _GO_LIB = "w/a/x.go", "b/y.go", "lib/l.go"
_GO_OUTSIDE = {
    "w/go.work": "go 1.22\n\nuse (\n\t./a\n\t../b\n)\n",
    "w/a/go.mod": "module example.com/a\n\nrequire example.com/dep v1.0.0\n",
    _GO_X: "package a\n",
    "b/go.mod": "module example.com/b\n\nreplace example.com/dep => ../v1\n",
    _GO_Y: "package b\n",
    "lib/go.mod": "module lib\n",
    _GO_LIB: "package lib\n",
}
_GO_REPLACED = "module example.com/b\n\nreplace example.com/dep => ../v2\n"
_GO_SUMS = {
    "w/go.work": "go 1.22\n\nuse (\n\t./a\n\t./b\n)\n",
    "w/go.work.sum": "example.com/dep v1.0.0 h1:one=\n",
    "w/a/go.mod": "module example.com/a\n",
    "w/a/x.go": "package a\n",
    "w/b/go.mod": "module example.com/b\n",
    "w/b/go.sum": "example.com/dep v1.0.0 h1:one=\n",
    "w/b/y.go": "package b\n",
    "lib/go.mod": "module lib\n",
    _GO_LIB: "package lib\n",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["w/go.work.sum", "w/b/go.sum"])
async def test_a_go_batch_marks_the_workspace_files_a_checksum_file_change_reaches(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, changed: str
) -> None:
    """The native pass and the harness build every module below `w/go.work` whole for a
    window that changes only `w/go.work.sum`, or `w/b/go.sum`, as they do for a `go.work`
    or a `go.mod`; the fast tier keeps no row of either. With each module applied at `c1`,
    `lib`'s batch of `c2`, which changes only that file, marks `w/a/x.go` and `w/b/y.go`,
    which it does not list, by the mirror's window: `w/a/x.go` for `w/b/go.sum` through the
    workspace alone."""
    root = tmp_path / "mirror"
    c = _commits(root, [("c1", _GO_SUMS), ("c2", {changed: "example.com/dep v1.0.0 h1:two=\n"})])
    org, ns = unique_org("scip-go-sums"), "code-go-sums"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = ["w/a/x.go", "w/b/y.go", _GO_LIB]
    written = [*paths, "w/go.work", "w/a/go.mod", "w/b/go.mod", "lib/go.mod"]
    blobs = {p: _git(root, "rev-parse", f"{c['c2']}:{p}") for p in written}
    _fast_tier_writes(ch_client, org, ns, written, _ago(180), c["c2"], blobs)
    for i, path in enumerate(paths):
        seeded = ScipDelta(commit=c["c1"], files=[_symbol_file(path, path)])
        await _stage(repo, org, ns, seeded, producer="go")
        await _apply_uploads(org, monkeypatch, _ago(170 - i))
    batch = ScipDelta(commit=c["c2"], base=c["c1"], files=[_symbol_file(_GO_LIB, "l.c2")])
    await _stage(repo, org, ns, batch, producer="go")
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert await repo.get_state(org, ns, "scip_commit_go") == c["c2"]
    assert await repo.scip_stale_paths(org, ns, paths) == {"w/a/x.go", "w/b/y.go"}


_GO_LINKED = {
    "w/go.work": "go 1.22\n\nuse (\n\t./a\n\t./b\n)\n",
    "w/a/module.txt": "module example.com/a\n\nreplace example.com/dep => ../v1\n",
    "w/a/go.mod": _Link("module.txt"),
    "w/a/x.go": "package a\n",
    "w/b/go.mod": "module example.com/b\n",
    "w/b/y.go": "package b\n",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["unbuilt", "module-batches", "built-first", "other-change"])
async def test_a_go_batch_marks_the_files_a_linked_go_mod_s_target_change_reaches(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, order: str
) -> None:
    """`w/a/go.mod` is a link to `w/a/module.txt`, and a commit edits only the `replace` in
    `module.txt`, which git reports as a change of that file alone: the go command reads it
    for `w/a` and, through `w/go.work`, for `w/b`. Read through the link at both ends, the
    `go.mod` changed: past a window no build covered, `w/b`'s batch marks `w/a/x.go` with
    the window, and with each module applied at `c1`, `w/b`'s batch of `c2` marks
    `w/a/x.go`. Where `w/a`'s batch of `c2` applied first, its build read the new `replace`
    through the link, and `w/b`'s leaves the file; and a commit that changes only
    `w/b/y.go` changes nothing the link reads, so it marks none."""
    if order == "other-change":
        edit = {"w/b/y.go": "package b\n//\n"}
    else:
        edit = {"w/a/module.txt": "module example.com/a\n\nreplace example.com/dep => ../v2\n"}
    if order == "unbuilt":
        steps = [("base", _GO_LINKED), ("a", edit), ("b", {"w/b/y.go": "package b\n//\n"})]
    else:
        steps = [("c1", _GO_LINKED), ("c2", edit)]
    root = tmp_path / "mirror"
    c = _commits(root, steps)
    org, ns = unique_org("scip-go-linked"), "code-go-linked"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = ["w/a/x.go", "w/b/y.go"]
    written = [*paths, "w/go.work", "w/b/go.mod"]
    head = steps[-1][0]
    blobs = {p: _git(root, "rev-parse", f"{c[head]}:{p}") for p in written}
    _fast_tier_writes(ch_client, org, ns, written, _ago(180), c[head], blobs)

    async def apply(delta: ScipDelta, ago: int) -> None:
        await _stage(repo, org, ns, delta, producer="go")
        await _apply_uploads(org, monkeypatch, _ago(ago))

    marked = {"w/a/x.go"}
    if order == "unbuilt":
        await apply(ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in paths]), 170)
        b_batch = ScipDelta(commit=c["b"], base=c["a"], files=[_symbol_file("w/b/y.go", "y.b")])
        await apply(b_batch, 150)
        assert await repo.get_state(org, ns, "scip_commit_go") == c["b"]
        window = f"window:{c['base']}..{c['a']}"
        assert await repo.scip_stale_marks(org, ns, "go", value=window) == marked
    else:
        for i, path in enumerate(paths):
            await apply(ScipDelta(commit=c["c1"], files=[_symbol_file(path, path)]), 170 - i)
        if order == "built-first":
            a_batch = ScipDelta(commit=c["c2"], base=c["c1"], files=[_symbol_file(paths[0], "x2")])
            await apply(a_batch, 130)
            marked = set()
        elif order == "other-change":
            marked = set()
        b_batch = ScipDelta(commit=c["c2"], base=c["c1"], files=[_symbol_file(paths[1], "y2")])
        await apply(b_batch, 120)
        assert await repo.get_state(org, ns, "scip_commit_go") == c["c2"]
    assert await repo.scip_stale_paths(org, ns, paths) == marked


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["whole", "no-workspace-row"])
@pytest.mark.parametrize("order", ["unbuilt", "module-batches"])
async def test_a_go_batch_marks_a_workspace_s_files_for_a_module_it_uses_from_outside(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, order: str, scope: str
) -> None:
    """`w/go.work` uses `./a` and `../b`, and a commit changes only the `replace` in
    `b/go.mod`, which the workspace's MVS reads for `w/a`. Past a window no build covered
    that holds the change, a batch of `lib` marks `w/a/x.go` and `b/y.go` with the window;
    and with each module applied at `c1`, `b`'s batch of `c2` marks `w/a/x.go`, which it
    does not list. `lib/l.go`, below no `go.work`, is not marked. The layout is the
    mirror's, so the same holds where the fast tier's scope (`w/a/`, `b/`, `lib/`) leaves
    it no row of `w/go.work`."""
    if order == "unbuilt":
        steps = [("base", _GO_OUTSIDE), ("a", {"b/go.mod": _GO_REPLACED}), ("b", {_GO_LIB: "//\n"})]
    else:
        steps = [("c1", _GO_OUTSIDE), ("c2", {"b/go.mod": _GO_REPLACED})]
    root = tmp_path / "mirror"
    c = _commits(root, steps)
    org, ns = unique_org("scip-go-outside"), "code-go-outside"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [_GO_X, _GO_Y, _GO_LIB]
    written = [*paths, "w/a/go.mod", "b/go.mod", "lib/go.mod"]
    if scope == "whole":
        written.append("w/go.work")
    head = steps[-1][0]
    blobs = {p: _git(root, "rev-parse", f"{c[head]}:{p}") for p in written}
    _fast_tier_writes(ch_client, org, ns, written, _ago(180), c[head], blobs)

    async def apply(delta: ScipDelta, ago: int) -> None:
        await _stage(repo, org, ns, delta, producer="go")
        await _apply_uploads(org, monkeypatch, _ago(ago))

    if order == "unbuilt":
        await apply(ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in paths]), 170)
        await apply(
            ScipDelta(commit=c["b"], base=c["a"], files=[_symbol_file(_GO_LIB, "l.b")]), 150
        )
        assert await repo.get_state(org, ns, "scip_commit_go") == c["b"]
        window = f"window:{c['base']}..{c['a']}"
        assert {_GO_X, _GO_Y} <= await repo.scip_stale_marks(org, ns, "go", value=window)
        assert _GO_LIB not in await repo.scip_stale_paths(org, ns, paths)
    else:
        for i, path in enumerate(paths):
            await apply(ScipDelta(commit=c["c1"], files=[_symbol_file(path, path)]), 170 - i)
        replaced = ScipDelta(commit=c["c2"], base=c["c1"], files=[_symbol_file(_GO_Y, "y.c2")])
        await apply(replaced, 120)
        assert await repo.get_state(org, ns, "scip_commit_go") == c["c2"]
        assert await repo.scip_stale_paths(org, ns, paths) == {_GO_X}


@pytest.mark.asyncio
async def test_a_batch_past_a_window_that_retargets_a_link_marks_no_file_of_its_name(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`x` retargets the link `lib/view.ts` from `a.ts` to `b.ts` in a tree that holds no
    `package.json`: the link's name stays, so the project's `include` keeps the same file
    of that name and gives `lib/view.tsx` back to no project, as the harness's `same-name`
    reads only added and deleted files. The batch of `y`, built from `x`, applies with the
    watermark at `b` and leaves `lib/view.tsx` unmarked."""
    view, tsx, other = "lib/view.ts", "lib/view.tsx", "app/z.ts"
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            (
                "base",
                {
                    "lib/a.ts": "export const a = 1\n",
                    "lib/b.ts": "export const a = 2\n",
                    view: _Link("a.ts"),
                    tsx: "export const v = 1\n",
                    other: "// base\n",
                },
            ),
            ("b", {}),
            ("x", {view: _Link("b.ts")}),
            ("y", {other: "// y\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-relinked-name"), "code-ts-relinked-name"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    blobs = {p: _git(root, "rev-parse", f"{c['y']}:{p}") for p in (tsx, other)}
    _fast_tier_writes(ch_client, org, ns, [tsx, other], _ago(180), c["y"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in (tsx, other)])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    moved = ScipDelta(commit=c["b"], base=c["base"])
    await _stage_and_apply(repo, org, ns, monkeypatch, moved, 160)
    past = ScipDelta(commit=c["y"], base=c["x"], files=[_symbol_file(other, "z.y")])
    await _stage_and_apply(repo, org, ns, monkeypatch, past, 120)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["y"]
    assert await repo.scip_stale_paths(org, ns, [tsx, other]) == set()


@pytest.mark.asyncio
async def test_a_batch_past_a_window_that_moved_a_file_where_no_package_is_marks_no_importer(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`x` moves `packages/lib/src/api.ts` to `api.ts` in a tree that holds no
    `package.json`, so no package's export resolves to either, and `y` changes
    `packages/app/src/z.ts`. The batch of `y`, built from `x`, applies with the watermark
    at `b` and leaves `packages/app/src/a.ts` unmarked, as the moved path reaches nothing
    there (`_holds_package`)."""
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            (
                "base",
                {
                    _LIB_SRC_API: "export const b = 1\n",
                    _APP: "import { b } from '../../lib/src/api'\n",
                    _APP_OTHER: "// base\n",
                },
            ),
            ("a", {}),
            ("b", {}),
            ("x", {_LIB_SRC_API: None, _LIB_API: "export const b = 1\n"}),
            ("y", {_APP_OTHER: "// y\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-no-package"), "code-ts-no-package"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    blobs = {p: _git(root, "rev-parse", f"{c['y']}:{p}") for p in (_APP, _APP_OTHER)}
    _fast_tier_writes(ch_client, org, ns, [_APP, _APP_OTHER], _ago(180), c["y"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, p) for p in (_APP, _APP_OTHER)])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    await _stage_and_apply(
        repo, org, ns, monkeypatch, ScipDelta(commit=c["b"], base=c["base"]), 160
    )
    past = ScipDelta(commit=c["y"], base=c["x"], files=[_symbol_file(_APP_OTHER, "z.y")])
    await _stage_and_apply(repo, org, ns, monkeypatch, past, 120)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["y"]
    assert await repo.scip_stale_marks(org, ns, "typescript") == set()
    assert await repo.scip_stale_paths(org, ns, [_APP, _APP_OTHER]) == set()


@pytest.mark.asyncio
async def test_a_late_batch_leaves_a_file_a_later_batch_dropped_with_no_rows_to_retire(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`web/extra.ts` keeps its bytes; `base` leaves it out of the project, `a`'s config
    takes it in and `b`'s leaves it out again, and `a` adds `lib/n.ts` in another project.
    The batch of `b`, built from `a`, applies first and deletes `web/extra.ts`, which holds
    no rows to retire: the deletion is kept as `b`'s build's. The late batch of `a` then
    leaves the file, with no rows, marked stale at `a`, and writes `lib/n.ts`, which no
    later build dropped."""
    extra, added, config = "web/extra.ts", "lib/n.ts", "web/tsconfig.json"
    root = tmp_path / "mirror"
    out, into = '{"files": ["app.ts"]}\n', '{"files": ["app.ts", "extra.ts"]}\n'
    c = _commits(
        root,
        [
            ("base", {TS: "f()\n", extra: "x()\n", config: out}),
            ("a", {config: into, added: "n()\n"}),
            ("b", {config: out}),
        ],
    )
    org, ns = unique_org("scip-ts-config-out"), "code-ts-config-out"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [TS, extra, added]
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["b"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(TS, "app.f")])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 150)
    dropped = ScipDelta(commit=c["b"], base=c["a"], deleted_files=[extra])
    await _stage_and_apply(repo, org, ns, monkeypatch, dropped, 120)
    files = [_symbol_file(extra, "extra.x"), _symbol_file(added, "n")]
    taken = ScipDelta(commit=c["a"], base=c["base"], files=files)
    await _stage_and_apply(repo, org, ns, monkeypatch, taken, 60)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert await _names(repo, org, ns, extra) == set()
    assert await _names(repo, org, ns, added) == {"n"}
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["a"]) == {extra}


@pytest.mark.asyncio
async def test_a_late_batch_leaves_a_file_an_in_order_batch_dropped_with_no_rows(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`web/extra.ts` keeps its bytes: `base` leaves it out, `a`'s config takes it in, `h`
    keeps it and `b`'s config leaves it out again. The batch of `h`, built from `a`, applies
    first, then the batch of `b`, built from `h`, in order, which deletes the file with no
    rows to retire. The late batch of `a` leaves it, with no rows, marked at `a`."""
    extra, other, config = "web/extra.ts", "pkg/h.ts", "web/tsconfig.json"
    root = tmp_path / "mirror"
    out, into = '{"files": ["app.ts"]}\n', '{"files": ["app.ts", "extra.ts"]}\n'
    c = _commits(
        root,
        [
            ("base", {TS: "f()\n", extra: "x()\n", other: "// base\n", config: out}),
            ("a", {config: into}),
            ("h", {other: "// h\n"}),
            ("b", {config: out}),
        ],
    )
    org, ns = unique_org("scip-ts-config-out-3"), "code-ts-config-out-3"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [TS, extra, other]
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["b"], blobs)
    seeded = ScipDelta(
        commit=c["base"], files=[_symbol_file(TS, "app.f"), _symbol_file(other, "h")]
    )
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    built = ScipDelta(commit=c["h"], base=c["a"], files=[_symbol_file(other, "h.h")])
    await _stage_and_apply(repo, org, ns, monkeypatch, built, 150)
    dropped = ScipDelta(commit=c["b"], base=c["h"], deleted_files=[extra])
    await _stage_and_apply(repo, org, ns, monkeypatch, dropped, 120)
    taken = ScipDelta(commit=c["a"], base=c["base"], files=[_symbol_file(extra, "extra.x")])
    await _stage_and_apply(repo, org, ns, monkeypatch, taken, 60)
    assert await _names(repo, org, ns, extra) == set()
    assert extra in await repo.scip_stale_marks(org, ns, "typescript", value=c["a"])


@pytest.mark.asyncio
@pytest.mark.parametrize("older", [False, True], ids=["none", "older"])
async def test_a_late_batch_leaves_a_file_an_earlier_late_batch_dropped_with_no_rows(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, older: bool
) -> None:
    """`web/extra.ts` keeps its bytes: `base` leaves it out, `a`'s config takes it in, `b`'s
    leaves it out again, and `c` changes another project. The batch of `c`, built from `b`,
    applies first; then `b`'s, late, deletes the file with no rows to retire, and records
    the deletion, as no later build did, over the record of an older build where `base`'s
    rebuild deleted the file too; then `a`'s, late too, leaves the file, with no rows,
    marked at `a`."""
    extra, other, config = "web/extra.ts", "pkg/c.ts", "web/tsconfig.json"
    root = tmp_path / "mirror"
    out, into = '{"files": ["app.ts"]}\n', '{"files": ["app.ts", "extra.ts"]}\n'
    c = _commits(
        root,
        [
            ("base", {TS: "f()\n", extra: "x()\n", other: "// base\n", config: out}),
            ("a", {config: into}),
            ("b", {config: out}),
            ("c", {other: "// c\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-config-out-l"), "code-ts-config-out-l"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [TS, extra, other]
    blobs = {p: _git(root, "rev-parse", f"{c['c']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["c"], blobs)
    seeded = ScipDelta(
        commit=c["base"],
        files=[_symbol_file(TS, "app.f"), _symbol_file(other, "c")],
        deleted_files=[extra] if older else [],
    )
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 170)
    first = ScipDelta(commit=c["c"], base=c["b"], files=[_symbol_file(other, "c.c")])
    await _stage_and_apply(repo, org, ns, monkeypatch, first, 150)
    dropped = ScipDelta(commit=c["b"], base=c["a"], deleted_files=[extra])
    await _stage_and_apply(repo, org, ns, monkeypatch, dropped, 120)
    taken = ScipDelta(commit=c["a"], base=c["base"], files=[_symbol_file(extra, "extra.x")])
    await _stage_and_apply(repo, org, ns, monkeypatch, taken, 60)
    assert await _names(repo, org, ns, extra) == set()
    assert extra in await repo.scip_stale_marks(org, ns, "typescript", value=c["a"])


@pytest.mark.asyncio
@pytest.mark.parametrize("document", ["empty", "held", "declaration"])
async def test_a_late_batch_leaves_a_file_a_later_build_compiled_to_no_rows(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, document: str
) -> None:
    """`web/extra.ts` holds only a call at `base`, `a` adds an exported function to it and
    `b` restores the bytes of `base`. The batch of `b`, built from `a`, applies first: its
    document of the file holds no symbol or edge, or only an edge held on the kind of a
    target the store does not hold, or only a call on a line the parser tier's class
    skeleton holds outside every function, both of which the apply drops, and the file
    holds no compiler row, so the build is kept as `b`'s, as a deletion with no rows to
    retire is. The late batch of `a` then leaves the file, with no rows, marked stale at
    `a`: written, its function would read as the newest build's."""
    extra = "web/extra.ts"
    root = tmp_path / "mirror"
    call, added = "console.log(1)\n", "console.log(1)\nexport function transient() {}\n"
    c = _commits(
        root,
        [("base", {TS: "f()\n", extra: call}), ("a", {extra: added}), ("b", {extra: call})],
    )
    org, ns = unique_org("scip-ts-empty-doc"), "code-ts-empty-doc"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [TS, extra]
    blobs = {p: _git(root, "rev-parse", f"{c['base']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["base"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(TS, "app.f")])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 150)
    call = [ScipEdge(from_qualified_name="extra", to_qualified_name="unseen", line=1)]
    if document == "declaration":
        skeleton = build_row(
            "code_chunks",
            org=org,
            namespace=ns,
            path=extra,
            chunk_id=str(uuid.uuid4()),
            kind="class_skeleton",
            scope="Extra",
            start_line=1,
            end_line=2,
        )
        await repo.insert_rows("code_chunks", [skeleton])
    built = ScipFile(
        path=extra,
        edges=call if document == "declaration" else [],
        held_edges=call if document == "held" else [],
    )
    empty = ScipDelta(commit=c["b"], base=c["a"], files=[built])
    await _stage_and_apply(repo, org, ns, monkeypatch, empty, 120)
    assert await repo.get_state(org, ns, f"scip_dropped:typescript:{extra}") == c["b"]
    taken = ScipDelta(commit=c["a"], base=c["base"], files=[_symbol_file(extra, "transient")])
    await _stage_and_apply(repo, org, ns, monkeypatch, taken, 60)
    assert await _names(repo, org, ns, extra) == set()
    assert extra in await repo.scip_stale_marks(org, ns, "typescript", value=c["a"])
    assert await repo.scip_stale_paths(org, ns, [extra]) == {extra}


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [False, True], ids=["left-first", "moved-to-first"])
@pytest.mark.parametrize("kept", [False, True], ids=["last-row", "one-row"])
async def test_a_late_batch_leaves_a_file_a_row_of_which_a_later_build_moved_away(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kept: bool, first: bool
) -> None:
    """`web/old.ts` defines `moved` at `base`, `a` replaces it with `transient` and `b`
    defines `moved` in `web/new.ts` instead, leaving the old file with no declaration, or
    with `stay`, which it held all along. The batch of `b`, built from `a`, applies first:
    the old file's row of `moved` went to another file, which a merge of the table can
    leave as the key's only row, so the retirement is no record of `b`. The build is kept
    as `b`'s all the same, recorded where the file holds no row and its unchanged row
    written again at `b` where it holds one, and the late batch of `a`, after the merge,
    leaves the file, marked stale at `a`: written, `transient` would read as the newest
    build's. The moved symbol keeps its row in either order of the round's files."""
    old, new = "web/old.ts", "web/new.ts"
    root = tmp_path / "mirror"
    moved, stay = "export function moved() {}\n", "export function stay() {}\n" if kept else ""
    c = _commits(
        root,
        [
            ("base", {TS: "f()\n", old: moved + stay}),
            ("a", {old: "export function transient() {}\n" + stay}),
            ("b", {old: "// moved out\n" + stay, new: moved}),
        ],
    )
    org, ns = unique_org("scip-ts-moved-out"), "code-ts-moved-out"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [TS, old, new]
    blobs = {p: _git(root, "rev-parse", f"{c['b']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["b"], blobs)
    held = [ScipSymbol(qualified_name="stay", line_start=3, line_end=4)] if kept else []

    def old_file(*names: str) -> ScipFile:
        defined = [ScipSymbol(qualified_name=n, line_start=1, line_end=2) for n in names]
        return ScipFile(path=old, symbols=[*defined, *held])

    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(TS, "app.f"), old_file("moved")])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 150)
    files = [old_file(), _symbol_file(new, "moved")]
    built = ScipDelta(commit=c["b"], base=c["a"], files=files[::-1] if first else files)
    await _stage_and_apply(repo, org, ns, monkeypatch, built, 120)
    ch_client.command("OPTIMIZE TABLE loom.code_symbols FINAL")
    taken = ScipDelta(commit=c["a"], base=c["base"], files=[old_file("transient")])
    await _stage_and_apply(repo, org, ns, monkeypatch, taken, 60)
    assert await _names(repo, org, ns, old) == ({"stay"} if kept else set())
    assert await _names(repo, org, ns, new) == {"moved"}
    assert old in await repo.scip_stale_marks(org, ns, "typescript", value=c["a"])


@pytest.mark.asyncio
@pytest.mark.parametrize("record", ["replaced", "kept", "unread"])
async def test_parts_an_upload_replaced_after_the_poll_apply_no_file_under_the_polled_commit(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    """The pass's poll names the batch at `C2`, and before it reads the parts an upload
    sends a delta of `C1` under the same ID, as the release before's `code.scip_ingest`
    takes one. The parts are bound to the polled commit: none of `C1`'s files is written
    as `C2`'s and the watermark does not move. Where the upload's record of `C1` has
    landed too, the batch stays pending, and the next pass applies `C1`'s delta at `C1`.
    Where the record still names `C2`, or cannot be read again, the batch stays pending
    while the upload's own record may follow its part, and a pass after that records it
    failed."""
    org, ns = unique_org("scip-ts-rebound"), "code-ts-rebound"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180))
    polled = ScipDelta(commit=C2, files=[_symbol_file(TS, "app.c2")])
    batch = await _stage(repo, org, ns, polled, producer="scip-typescript")
    replacement = ScipDelta(commit=C1, files=[_symbol_file(TS, "app.c1")])
    read = CodeRepo.scip_parts

    async def replaced(self: CodeRepo, *args: Any) -> Any:
        if record == "replaced":
            await _stage(repo, org, ns, replacement, producer="scip-typescript", batch=batch)
        else:
            payload = replacement.model_dump_json()
            digest = hashlib.sha256(payload.encode()).hexdigest()
            await repo.insert_scip_part(org, ns, batch, 0, payload, digest)
        return await read(self, *args)

    async def unread(*_args: Any, **_kw: Any) -> None:
        raise BackendUnavailableError("the record's read did not answer")

    result = scip_apply.CodeScipApplyResult()
    with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
        patch.setattr(CodeRepo, "scip_parts", replaced)
        if record == "unread":
            patch.setattr(CodeRepo, "get_scip_batch", unread)
        await scip_apply._run(result)
    assert await _names(repo, org, ns, TS) == set()
    assert await repo.get_state(org, ns, "scip_commit_ts") == ""
    assert (result.batches_held, result.batches_failed) == (1, 0)
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "pending"
    if record != "replaced":
        after = scip_apply.CodeScipApplyResult()
        with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
            # no record followed the part, stamped up to a second past the one it replaced
            patch.setattr(scip_apply, "_PARTS_LAND_S", -2.0)
            await scip_apply._run(after)
        assert after.batches_failed == 1
        status = await repo.get_scip_batch(org, ns, batch) or {}
        assert status.get("status") == "failed"
        assert C1[:12] in str(status.get("error")) and C2[:12] in str(status.get("error"))
        return
    await _apply_uploads(org, monkeypatch, None)
    assert await repo.get_state(org, ns, "scip_commit_ts") == C1
    assert await _names(repo, org, ns, TS) == {"app.c1"}


def _only(insert: Callable[..., Awaitable[None]], *, seq: int) -> Callable[..., Awaitable[None]]:
    """`insert_scip_part` that stores the part at `seq` alone."""

    async def stored(org: str, ns: str, batch: str, at: int, payload: str, digest: str) -> None:
        if at == seq:
            await insert(org, ns, batch, at, payload, digest)

    return stored


async def _stage_parts(
    repo: CodeRepo, org: str, ns: str, delta: ScipDelta, payloads: list[str], batch: str
) -> None:
    """Stage `payloads` as the parts of `batch`, a TypeScript batch of `delta`'s commit, each
    followed by the batch's record, as `code.scip_ingest` stages them."""
    for seq, payload in enumerate(payloads):
        digest = hashlib.sha256(payload.encode()).hexdigest()
        await repo.insert_scip_part(org, ns, batch, seq, payload, digest)
        await repo.upsert_scip_batch(
            org,
            ns,
            batch,
            commit_sha=delta.commit,
            base_sha=delta.base,
            total_parts=len(payloads),
            producer="scip-typescript",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["read", "applied", "moved"])
async def test_parts_replaced_by_others_of_their_commit_and_tier_are_applied_by_the_next_pass(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """An upload replaces the batch's part with another delta of the same commit and
    producer once the pass has read the parts, once it has applied them, or once their move
    has landed. The record names what the poll read either way, and the batch is not
    recorded applied for the parts the upload replaced: it stays pending, and the next pass
    applies the replacement."""
    org, ns = unique_org("scip-ts-same"), "code-ts-same"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180))
    polled = ScipDelta(commit=C2, files=[_symbol_file(TS, "app.old")])
    batch = await _stage(repo, org, ns, polled, producer="scip-typescript")
    replacement = ScipDelta(commit=C2, files=[_symbol_file(TS, "app.new")])
    read, apply, upsert = CodeRepo.scip_parts, scip_delta.apply_delta, CodeRepo.upsert_scip_batch

    async def replace() -> None:
        await _stage(repo, org, ns, replacement, producer="scip-typescript", batch=batch)

    async def reads(self: CodeRepo, *args: Any) -> Any:
        parts = await read(self, *args)
        await replace()
        return parts

    async def applies(*args: Any, **kw: Any) -> Any:
        stats = await apply(*args, **kw)
        await replace()
        return stats

    async def records(self: CodeRepo, *args: Any, **kw: Any) -> None:
        if kw.get("status") == "applied":
            await replace()
        await upsert(self, *args, **kw)

    result = scip_apply.CodeScipApplyResult()
    with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
        if when == "read":
            patch.setattr(CodeRepo, "scip_parts", reads)
        elif when == "applied":
            patch.setattr(scip_delta, "apply_delta", applies)
        else:
            patch.setattr(CodeRepo, "upsert_scip_batch", records)
        await scip_apply._run(result)
    applied = (0, 1) if when == "moved" else (1, 0)  # the move landed before the upload
    assert (result.batches_held, result.batches_applied) == applied
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "pending"
    if when != "moved":  # no move vouched for the parts the upload replaced
        assert await repo.get_state(org, ns, "scip_commit_ts") == ""
    if when == "read":  # and none of their rows was written
        assert await _names(repo, org, ns, TS) == set()
    await _apply_uploads(org, monkeypatch, None)
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await repo.get_state(org, ns, "scip_commit_ts") == C2
    assert await _names(repo, org, ns, TS) == {"app.new"}


@pytest.mark.asyncio
async def test_a_replacement_of_fewer_parts_applies_without_the_parts_it_left_behind(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch of two parts is held at its move, and the upload sends its delta again as one
    part under the same ID, as the release before's `code.scip_ingest` takes it. The
    second part of the first upload is still stored: the replacement is the one part its
    record declares."""
    org, ns = unique_org("scip-ts-fewer"), "code-ts-fewer"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180))
    first = ScipDelta(commit=C1, files=[_symbol_file(TS, "app.old")])
    whole, batch = first.model_dump_json(), uuid.uuid4().hex
    await _stage_parts(repo, org, ns, first, [whole[:-1], whole[-1:]], batch)

    async def held(*_args: Any, **_kw: Any) -> bool:
        return False

    with monkeypatch.context() as patch:
        patch.setattr(scip_apply, "_publish", held)
        await _apply_uploads(org, monkeypatch, _ago(120))
    assert await _names(repo, org, ns, TS) == {"app.old"}
    second = ScipDelta(commit=C1, files=[_symbol_file(TS, "app.new")])
    await _stage_parts(repo, org, ns, second, [second.model_dump_json()], batch)
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await _names(repo, org, ns, TS) == {"app.new"}
    assert await repo.scip_stale_paths(org, ns, [TS]) == set()


@pytest.mark.asyncio
async def test_a_part_past_a_batch_s_count_stands_in_for_none_of_its_parts(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upload of three parts stored its first and its last, and one of two parts under
    the same ID, as the release before's `code.scip_ingest` takes it, stored its first:
    the batch waits for its second part, which the last of the three is not, and applies
    once it is in."""
    org, ns = unique_org("scip-ts-past"), "code-ts-past"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180))
    batch, digest = uuid.uuid4().hex, hashlib.sha256(b"{").hexdigest()
    for seq in (0, 2):
        await repo.insert_scip_part(org, ns, batch, seq, "{", digest)
    delta = ScipDelta(commit=C1, files=[_symbol_file(TS, "app.new")])
    whole = delta.model_dump_json()
    parts = [whole[:-1], whole[-1:]]
    with monkeypatch.context() as patch:
        patch.setattr(repo, "insert_scip_part", _only(repo.insert_scip_part, seq=0))
        await _stage_parts(repo, org, ns, delta, parts, batch)
    assert await repo.scip_parts_received(org, ns, batch, 2) == 1
    assert await repo.pending_scip_producers(org, ns) == set()
    await _apply_uploads(org, monkeypatch, None)
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "pending"
    await _stage_parts(repo, org, ns, delta, parts, batch)
    assert await repo.pending_scip_producers(org, ns) == {"scip-typescript"}
    await _apply_uploads(org, monkeypatch, None)
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await _names(repo, org, ns, TS) == {"app.new"}


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", ["same-second", "slower-host"])
async def test_a_part_sent_again_is_the_newest_by_any_clock(
    monkeypatch: pytest.MonkeyPatch, sent: str
) -> None:
    """A part's stamp is in whole seconds of its writer's clock. One sent again in the
    second of the part it replaces, or through a host whose clock is 5 s behind, is the
    part the apply reads, whose hash the apply checks and whose age it waits by."""
    org, ns, batch = unique_org("scip-part-clock"), "code-part-clock", uuid.uuid4().hex
    repo = await _repo()
    at = datetime.now(UTC).replace(tzinfo=None, microsecond=900_000)
    behind = timedelta(seconds=5 if sent == "slower-host" else 0)
    for n in range(4):
        with monkeypatch.context() as patch:
            patch.setattr(scip_staging, "_now", lambda n=n: at - n * behind)
            await repo.insert_scip_part(org, ns, batch, 0, f"part {n}", f"{n}" * 64)
        (part,) = await repo.scip_parts(org, ns, batch, 1)
        assert part["payload"] == f"part {n}"
        assert part["stored_at"] == at.replace(microsecond=0) + timedelta(seconds=n)
        (stored,) = await repo.scip_part_hashes([(org, ns, batch)])
        assert sha_text(stored["payload_hash"]) == f"{n}" * 64


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["before", "after"])
async def test_an_upload_s_record_is_newer_than_the_settled_one_of_a_faster_clock(
    read: str,
) -> None:
    """The batch's record is of a host whose clock runs 5 s ahead, and the apply settles the
    batch one version past it while a part sent again lands. The upload's pending record
    takes a version past both, whether it reads the newest version before the apply's
    record lands or after it: the batch is pending, and the part is applied."""
    org, ns, batch = unique_org("scip-record-clock"), "code-record-clock", str(uuid.uuid4())
    repo = await _repo()
    ahead = time.time_ns() + 5_000_000_000
    await repo.upsert_scip_batch(org, ns, batch, total_parts=1, past=ahead)
    settle = functools.partial(
        repo.upsert_scip_batch, org, ns, batch, total_parts=1, status="applied", past=ahead + 1
    )
    if read == "after":
        await settle()
    await repo.upsert_scip_batch(org, ns, batch, total_parts=1)
    if read == "before":
        await settle()
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "pending"


@pytest.mark.asyncio
async def test_a_named_batch_an_upload_left_half_replaced_fails_and_holds_up_no_later_one(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch of two parts writes its file, and its move is held, so the tier's
    `applying_key` names it. An upload sends its first part again under the same ID and
    stops: the two stored are no delta. While the rest may follow the batch waits, the
    tier's next batch behind it; after that it is recorded failed, though the key names it,
    and the next batch applies and marks the file the first attempt wrote."""
    org, ns, other = unique_org("scip-ts-half"), "code-ts-half", "web/b.ts"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, other], _ago(180))
    first = ScipDelta(commit=C1, files=[_symbol_file(TS, "app.old")])
    whole, batch = first.model_dump_json(), uuid.uuid4().hex
    with monkeypatch.context() as patch:  # before the later batch, in the poll's order
        patch.setattr(scip_staging, "_now", lambda: _ago(150))
        await _stage_parts(repo, org, ns, first, [whole[:20], whole[20:]], batch)

    async def held(*_args: Any, **_kw: Any) -> bool:
        return False

    with monkeypatch.context() as patch:
        patch.setattr(scip_apply, "_publish", held)
        await _apply_uploads(org, monkeypatch, _ago(120))
    assert await repo.get_state(org, ns, "scip_commit_ts_applying") == str(uuid.UUID(batch))
    again = ScipDelta(commit=C1, files=[_symbol_file(other, "b.new")]).model_dump_json()
    digest = hashlib.sha256(again[:30].encode()).hexdigest()
    await repo.insert_scip_part(org, ns, batch, 0, again[:30], digest)
    later = ScipDelta(commit=C2, files=[_symbol_file(other, "b.later")])
    after = await _stage(repo, org, ns, later, producer="scip-typescript")
    passes = []
    for landing in (120.0, -2.0):  # the part's stamp is at most a second ahead
        result = scip_apply.CodeScipApplyResult()
        with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
            patch.setattr(scip_apply, "_PARTS_LAND_S", landing)
            await scip_apply._run(result)
        passes.append((result.batches_held, result.batches_failed, result.batches_applied))
    assert passes == [(1, 0, 0), (0, 1, 1)]
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "failed"
    assert (await repo.get_scip_batch(org, ns, after) or {}).get("status") == "applied"
    assert await repo.get_state(org, ns, "scip_commit_ts") == C2
    assert await repo.scip_stale_paths(org, ns, [TS, other]) == {TS}


@pytest.mark.asyncio
async def test_a_file_dropped_from_a_batch_applied_twice_reads_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch applies `web/app.ts` and moves the watermark, and an operator makes it pending
    again (`loom code scip-retry`): its second apply finds the file's rows unchanged, so it
    writes none of them, and moves the watermark for the same parts. An upload then replaces
    the part with a delta of `web/b.ts` alone. The file the first apply wrote is marked, though
    its rows are older than the second's name for itself."""
    _no_margin(monkeypatch)
    org, ns, other = unique_org("scip-ts-twice"), "code-ts-twice", "web/b.ts"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, other], _ago(300))
    first = ScipDelta(commit=C1, files=[_symbol_file(TS, "app")])
    batch = await _stage(repo, org, ns, first, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(200))
    await _stage(repo, org, ns, first, producer="scip-typescript", batch=batch)
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await repo.scip_stale_paths(org, ns, [TS]) == set()
    second = ScipDelta(commit=C1, files=[_symbol_file(other, "b")])
    await _stage(repo, org, ns, second, producer="scip-typescript", batch=batch)
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.scip_stale_paths(org, ns, [TS, other]) == {TS}


@pytest.mark.asyncio
async def test_a_file_dropped_by_a_replacement_that_first_failed_halfway_reads_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch of two parts applied `web/app.ts` at `C1`. An upload replaces its first part
    alone, by a delta of `web/b.ts`: the two are no delta, and the batch is recorded failed.
    The batch of `C2` that then moves the watermark marks `web/app.ts`, as its move takes the
    record of the apply that wrote it, so the file reads stale once the second part lands and
    the first batch applies."""
    org, ns, other = unique_org("scip-ts-halfway"), "code-ts-halfway", "web/b.ts"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, other], _ago(300))
    batch = uuid.uuid4().hex
    sent = [
        ScipDelta(commit=C1, files=[_symbol_file(f, n)]).model_dump_json()
        for f, n in ((TS, "app"), (other, "b"))
    ]
    old, new = [sent[0][:30], sent[0][30:]], [sent[1][:-1], sent[1][-1:]]
    for seq in (0, 1):
        await _send(org, ns, batch, C1, old, seq)
    await _apply_uploads(org, monkeypatch, _ago(240))
    assert await repo.scip_stale_paths(org, ns, [TS]) == set()
    await _send(org, ns, batch, C1, new, 0)
    result = scip_apply.CodeScipApplyResult()
    with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
        patch.setattr(scip_apply, "_PARTS_LAND_S", -2.0)  # no other part may follow
        await scip_apply._run(result)
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "failed"
    later = ScipDelta(commit=C2, files=[_symbol_file("web/c.ts", "c")])
    await _stage(repo, org, ns, later, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert await repo.get_state(org, ns, "scip_commit_ts") == C2
    assert await repo.scip_stale_marks(org, ns, "typescript") == {TS}
    await _send(org, ns, batch, C1, new, 1)
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await _names(repo, org, ns, other) == {"b"}
    assert TS in await repo.scip_stale_paths(org, ns, [TS, other])


async def _send(
    org: str, ns: str, batch: str, commit: str, parts: list[str], seq: int
) -> CodeScipIngestOutput:
    """Send the part at `seq` of `parts` through `code.scip_ingest`, as an uploader does."""
    return await ingest.handle_code_scip_ingest(
        CodeScipIngestInput(
            org=org,
            namespace=ns,
            batch_id=batch,
            seq=seq,
            total_parts=len(parts),
            commit_sha=commit,
            payload=parts[seq],
            producer="scip-typescript",
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("seen", ["sent-again", "lagging-poll"])
async def test_a_batch_applied_before_a_later_one_is_not_applied_again_over_it(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, seen: str
) -> None:
    """A pass applies the batch of `a`, then the one of `b`. The uploader sends `a`'s part
    once more, the same bytes, as after a request that timed out, and the pass runs between
    the part and the read of the batch's record after it; or the next poll is answered by
    a replica that still holds `a`'s batch pending. `a`'s batch stays applied, and the
    watermark stays at `b`, whose file reads current."""
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    git_dir, c, blobs = _history(tmp_path, ["web/tsconfig.json", TS])
    org, ns = unique_org("scip-ts-repeat"), "code-ts-repeat"
    _entry(monkeypatch, org, ns, git_dir)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["b"], blobs["b"])
    batch, later = str(uuid.uuid4()), str(uuid.uuid4())
    part = ScipDelta(commit=c["a"], files=[_symbol_file(TS, "a.f")]).model_dump_json()
    newer = ScipDelta(commit=c["b"], base=c["a"], files=[_symbol_file(TS, "b.f")]).model_dump_json()
    with monkeypatch.context() as patch:  # in this order in the poll
        patch.setattr(scip_staging, "_now", lambda: _ago(150))
        await _send(org, ns, batch, c["a"], [part], 0)
    await _send(org, ns, later, c["b"], [newer], 0)
    insert, poll = CodeRepo.insert_scip_part, CodeRepo.pending_scip_batches
    polled: list[Any] = []

    async def lands(self: CodeRepo, *args: Any, **kw: Any) -> None:
        await insert(self, *args, **kw)
        await _apply_uploads(org, monkeypatch, None)

    async def polls(self: CodeRepo, **kw: Any) -> Any:
        polled[:] = polled[:1] or await poll(self, **kw)  # then `a`'s batch alone
        return polled

    with monkeypatch.context() as patch:
        if seen == "sent-again":
            patch.setattr(CodeRepo, "insert_scip_part", lands)
            assert (await _send(org, ns, batch, c["a"], [part], 0)).complete
        else:
            patch.setattr(CodeRepo, "pending_scip_batches", polls)
            await _apply_uploads(org, monkeypatch, None)
        await _apply_uploads(org, monkeypatch, None)
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["b"]
    assert await repo.scip_stale_paths(org, ns, [TS]) == set()
    assert await _names(repo, org, ns, TS) == {"b.f"}


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", ["again", "last"])
async def test_a_part_that_ends_while_its_batch_applies_has_it_applied_once(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sent: str
) -> None:
    """A pass applies the batch of `a`, then the one of `b`, while an upload of `a`'s is
    under way: its one part sent again with the same bytes, or the last of its two, which
    the pass polls between its landing and its answer. The upload changes nothing the apply
    read, so `a`'s batch is recorded applied, and the next pass leaves the watermark at
    `b`."""
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    git_dir, c, blobs = _history(tmp_path, ["web/tsconfig.json", TS])
    org, ns = unique_org("scip-ts-under-way"), "code-ts-under-way"
    _entry(monkeypatch, org, ns, git_dir)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["b"], blobs["b"])
    batch, later = str(uuid.uuid4()), str(uuid.uuid4())
    whole = ScipDelta(commit=c["a"], files=[_symbol_file(TS, "a.f")]).model_dump_json()
    parts = [whole] if sent == "again" else [whole[:30], whole[30:]]
    newer = ScipDelta(commit=c["b"], base=c["a"], files=[_symbol_file(TS, "b.f")]).model_dump_json()
    with monkeypatch.context() as patch:  # in this order in the poll
        patch.setattr(scip_staging, "_now", lambda: _ago(150))
        await _send(org, ns, batch, c["a"], parts, 0)
    await _send(org, ns, later, c["b"], [newer], 0)
    insert, apply = CodeRepo.insert_scip_part, scip_delta.apply_delta
    applying, uploaded = asyncio.Event(), asyncio.Event()
    passes: list[asyncio.Task[Any]] = []

    async def lands(self: CodeRepo, *args: Any) -> None:
        await insert(self, *args)
        passes.append(asyncio.create_task(_apply_uploads(org, monkeypatch, None)))
        await applying.wait()

    async def applies(*args: Any, **kw: Any) -> Any:
        applying.set()
        await uploaded.wait()
        return await apply(*args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(CodeRepo, "insert_scip_part", lands)
        patch.setattr(scip_delta, "apply_delta", applies)
        assert (await _send(org, ns, batch, c["a"], parts, len(parts) - 1)).complete
        uploaded.set()
        await passes[0]
    for _ in range(2):  # and the next pass applies neither again
        assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
        assert await repo.get_state(org, ns, "scip_commit_ts") == c["b"]
        assert await repo.scip_stale_paths(org, ns, [TS]) == set()
        await _apply_uploads(org, monkeypatch, None)
    assert await _names(repo, org, ns, TS) == {"b.f"}


@pytest.mark.asyncio
@pytest.mark.parametrize("half", ["reads", "does-not-read"])
async def test_an_upload_a_pass_read_half_of_is_applied_once_it_is_whole(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, half: str
) -> None:
    """An upload sends a pending batch of two parts again, and a pass runs between its
    two. Where its first part reads as a delta beside the old second one, the pass applies
    the two and the batch is settled; where it does not, and the second comes past the time
    it is waited for, the batch fails. The second part replaces the one the pass read either
    way: the batch is pending again, and the next pass applies the upload whole."""
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    org, ns, other = unique_org("scip-ts-halves"), "code-ts-halves", "web/b.ts"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, other], _ago(180))

    def parts(tag: str, cut: int) -> list[str]:
        files = [_symbol_file(TS, f"app.{tag}"), _symbol_file(other, f"b.{tag}")]
        whole = ScipDelta(commit=C1, files=files).model_dump_json()
        at = whole.index(other) + cut
        return [whole[:at], whole[at:]]

    batch, old = str(uuid.uuid4()), parts("old", 0)
    new = parts("new", 0 if half == "reads" else len(other) + 1)
    for seq in (0, 1):
        await _send(org, ns, batch, C1, old, seq)
    await _send(org, ns, batch, C1, new, 0)
    with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
        patch.setattr(scip_apply, "_PARTS_LAND_S", -2.0)
        await scip_apply._run(scip_apply.CodeScipApplyResult())
    settled = "applied" if half == "reads" else "failed"
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == settled
    assert (await _send(org, ns, batch, C1, new, 1)).complete
    await _apply_uploads(org, monkeypatch, None)
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await _names(repo, org, ns, TS) == {"app.new"}
    assert await _names(repo, org, ns, other) == {"b.new"}
    assert await repo.scip_stale_paths(org, ns, [TS, other]) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("lands", ["as-the-pass-records-it", "once-it-is-applied"])
async def test_a_replacement_whose_insert_got_no_answer_is_applied_once_it_is_sent_again(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, lands: str
) -> None:
    """An upload replaces the batch's part as the pass records the batch applied, or after
    that. The part lands, but its insert gets no answer, so the upload records nothing and
    the batch stays applied for the old part. Sent again, the part repeats the newest copy
    stored, not the one the pass read: the next pass applies it."""
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    org, ns = unique_org("scip-ts-unanswered"), "code-ts-unanswered"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180))
    old, new = (
        ScipDelta(commit=C1, files=[_symbol_file(TS, f"app.{tag}")]).model_dump_json()
        for tag in ("old", "new")
    )
    batch = str(uuid.uuid4())
    await _send(org, ns, batch, C1, [old], 0)
    insert, upsert = CodeRepo.insert_scip_part, CodeRepo.upsert_scip_batch

    async def unanswered(self: CodeRepo, *args: Any, **kw: Any) -> None:
        await insert(self, *args, **kw)
        raise BackendUnavailableError("the insert did not answer")

    async def lost() -> None:
        with monkeypatch.context() as patch:
            patch.setattr(CodeRepo, "insert_scip_part", unanswered)
            with pytest.raises(BackendUnavailableError):
                await _send(org, ns, batch, C1, [new], 0)

    async def records(self: CodeRepo, *args: Any, **kw: Any) -> None:
        if kw.get("status") == "applied":
            await lost()
        await upsert(self, *args, **kw)

    with monkeypatch.context() as patch:
        if lands == "as-the-pass-records-it":
            patch.setattr(CodeRepo, "upsert_scip_batch", records)
        await _apply_uploads(org, monkeypatch, None)
    if lands == "once-it-is-applied":
        await lost()
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await _names(repo, org, ns, TS) == {"app.old"}
    assert (await _send(org, ns, batch, C1, [new], 0)).complete
    await _apply_uploads(org, monkeypatch, None)
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await _names(repo, org, ns, TS) == {"app.new"}


@pytest.mark.asyncio
async def test_a_replica_behind_a_replaced_batch_s_parts_does_not_fail_it(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upload of `C2` replaced the batch of `C1` under its ID before the poll, and a read
    that is not sequential answers from a replica that holds `C1`'s part: the parts are
    read as the upload left them, and the batch applies."""
    org, ns = unique_org("scip-ts-lag"), "code-ts-lag"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180))
    older = ScipDelta(commit=C1, files=[_symbol_file(TS, "app.c1")])
    batch = await _stage(repo, org, ns, older, producer="scip-typescript")
    read = CodeRepo.scip_parts
    behind = await repo.scip_parts(org, ns, batch, 1)
    newer = ScipDelta(commit=C2, files=[_symbol_file(TS, "app.c2")])
    await _stage(repo, org, ns, newer, producer="scip-typescript", batch=batch)

    async def lagging(self: CodeRepo, *args: Any) -> Any:
        return await read(self, *args) if sequential_reads_active() else behind

    with monkeypatch.context() as patch:
        patch.setattr(CodeRepo, "scip_parts", lagging)
        await _apply_uploads(org, monkeypatch, None)
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await _names(repo, org, ns, TS) == {"app.c2"}


@pytest.mark.asyncio
async def test_parts_an_upload_of_another_producer_replaced_after_the_poll_wait_for_the_next(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass's poll names a TypeScript batch at `C2`, and before it reads the parts an
    upload sends a Python delta of `C2` under the same ID, with its record, as an ingest
    pod of the release before takes it (this one's refuses the part). The commit
    matches, but the parts are another tier's: the batch stays pending, no file is written
    and no watermark moves, and the next pass applies the Python delta and moves the
    Python watermark."""
    org, ns = unique_org("scip-py-rebound"), "code-py-rebound"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, PY], _ago(180))
    polled = ScipDelta(commit=C2, files=[_symbol_file(TS, "app.c2")])
    batch = await _stage(repo, org, ns, polled, producer="scip-typescript")
    replacement = ScipDelta(commit=C2, files=[_symbol_file(PY, "run")])
    read = CodeRepo.scip_parts

    async def replaced(self: CodeRepo, *args: Any) -> Any:
        await _stage(repo, org, ns, replacement, producer="scip-python", batch=batch)
        return await read(self, *args)

    result = scip_apply.CodeScipApplyResult()
    with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
        patch.setattr(CodeRepo, "scip_parts", replaced)
        await scip_apply._run(result)
    assert (result.batches_held, result.batches_failed) == (1, 0)
    assert await _names(repo, org, ns, TS) == set() == await _names(repo, org, ns, PY)
    assert await repo.get_state(org, ns, "scip_commit_ts") == ""
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "pending"
    await _apply_uploads(org, monkeypatch, None)
    assert await repo.get_state(org, ns, "scip_commit_py") == C2
    assert await repo.get_state(org, ns, "scip_commit_ts") == ""
    assert await _names(repo, org, ns, PY) == {"run"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unread", ["is_ancestor", "has_commit", "registry"], ids=["order", "mirror", "registry"]
)
async def test_a_late_batch_whose_ancestry_read_fails_waits_for_a_pass_that_reads_it(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, unread: str
) -> None:
    """The build of `b` wrote `web/app.ts` without the call, then a late batch of `a`, which
    `b` follows, left the file, marked stale at `a`. Another batch of `a` then finds the
    mirror holding both commits and its ancestry read timing out, the mirror's probe for
    its commit failing, or the repository registry not read yet: it applies nothing and
    stays pending, the file still `b`'s and marked, and the pass after it, whose read
    works, applies it late and leaves the file too."""
    from server.code.app.index import gitrepo
    from server.code.domain.index.repos import RegistryUnread

    git_dir, c, blobs = _history(tmp_path, ["web/tsconfig.json", TS])
    org, ns = unique_org("scip-ts-unordered"), "code-ts-unordered"
    _entry(monkeypatch, org, ns, git_dir)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["b"], blobs["b"])
    call = ScipEdge(from_qualified_name="app.f", to_qualified_name="lib.g", line=1)
    caller = ScipFile(path=TS, symbols=_symbol_file(TS, "app.f").symbols, edges=[call])
    built = ScipDelta(commit=c["b"], files=[_symbol_file(TS, "app.f")])
    await _stage(repo, org, ns, built, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(120))
    await _stage(
        repo, org, ns, ScipDelta(commit=c["a"], files=[caller]), producer="scip-typescript"
    )
    await _apply_uploads(org, monkeypatch, _ago(90))
    assert await repo.live_edges_for_path(org, ns, TS, "scip") == []
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["a"]) == {TS}
    again = await _stage(
        repo, org, ns, ScipDelta(commit=c["a"], files=[caller]), producer="scip-typescript"
    )

    async def timed_out(*_args: Any, **_kw: Any) -> bool:
        raise gitrepo.GitTimedOut(f"git {unread} timed out")

    def unread_registry(*_args: Any) -> Any:
        raise RegistryUnread("the repository registry has not been read")

    result = scip_apply.CodeScipApplyResult()
    with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
        if unread == "registry":
            patch.setattr("server.code.domain.index.repos.repo_for_namespace", unread_registry)
        else:
            patch.setattr(gitrepo, unread, timed_out)
        patch.setattr(store_base, "_now", lambda: _ago(60))
        patch.setattr(scip_apply, "naive_utc_now_seconds", lambda: _ago(60))
        await scip_apply._run(result)
    assert (result.batches_held, result.batches_failed, result.batches_applied) == (1, 0, 0)
    assert (await repo.get_scip_batch(org, ns, again) or {}).get("status") == "pending"
    assert await repo.live_edges_for_path(org, ns, TS, "scip") == []
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert (await repo.get_scip_batch(org, ns, again) or {}).get("status") == "applied"
    assert await repo.live_edges_for_path(org, ns, TS, "scip") == []
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}


@pytest.mark.asyncio
async def test_a_late_batch_leaves_a_file_a_later_build_listed_with_unchanged_rows(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`base`, `a` and `b` hold the same bytes of `web/app.ts` and `web/lib.ts`, and `a`
    changes only the project's `tsconfig.json`, which resolves the file's import to
    `lib.g`. The builds of `base` and of `b`, which changes the configuration again, list
    the file with the same symbol and no call, so `b`'s finds every row unchanged. A late
    batch of `a` then finds both files listed by `b`'s build: it leaves `web/app.ts` as
    that build wrote it, without the call, marked stale at `a`, and applies `web/lib.ts`,
    on which the two builds agree, writing nothing."""
    lib = "web/lib.ts"
    git_dir, c, blobs = _history(tmp_path, ["web/tsconfig.json", TS, lib])
    org, ns = unique_org("scip-ts-unchanged"), "code-ts-unchanged"
    _entry(monkeypatch, org, ns, git_dir)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, lib], _ago(180), c["b"], blobs["b"])
    plain = [_symbol_file(TS, "app.f"), _symbol_file(lib, "lib.g")]
    await _stage(
        repo, org, ns, ScipDelta(commit=c["base"], files=plain), producer="scip-typescript"
    )
    await _apply_uploads(org, monkeypatch, _ago(150))
    rebuilt = ScipDelta(commit=c["b"], base=c["a"], files=plain)
    await _stage(repo, org, ns, rebuilt, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert await repo.scip_stale_paths(org, ns, [TS, lib]) == set()
    call = ScipEdge(from_qualified_name="app.f", to_qualified_name="lib.g", line=1)
    caller = ScipFile(path=TS, symbols=_symbol_file(TS, "app.f").symbols, edges=[call])
    late = ScipDelta(commit=c["a"], base=c["base"], files=[caller, _symbol_file(lib, "lib.g")])
    await _stage(repo, org, ns, late, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert await repo.live_edges_for_path(org, ns, TS, "scip") == []
    assert await repo.scip_stale_paths(org, ns, [TS, lib]) == {TS}
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["a"]) == {TS}


@pytest.mark.asyncio
async def test_a_file_a_build_kept_is_its_own_past_a_row_stamped_by_a_faster_clock(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """As above, but the worker that applied `base` runs 300 ms ahead of the one that
    applies `b`, which finds every row of `web/app.ts` unchanged: the row it writes again at
    `b` takes a version past the one it replaces, so the late batch of `a` still finds the
    file `b`'s and leaves it without the call."""
    git_dir, c, blobs = _history(tmp_path, ["web/tsconfig.json", TS])
    org, ns = unique_org("scip-ts-skew"), "code-ts-skew"
    _entry(monkeypatch, org, ns, git_dir)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["b"], blobs["b"])
    now = time.time_ns()
    plain = [_symbol_file(TS, "app.f")]
    call = ScipEdge(from_qualified_name="app.f", to_qualified_name="lib.g", line=1)
    caller = ScipFile(path=TS, symbols=_symbol_file(TS, "app.f").symbols, edges=[call])
    for delta, ahead, ago in (
        (ScipDelta(commit=c["base"], files=plain), 300_000_000, 150),
        (ScipDelta(commit=c["b"], base=c["a"], files=plain), 0, 120),
        (ScipDelta(commit=c["a"], base=c["base"], files=[caller]), 500_000_000, 60),
    ):
        with monkeypatch.context() as clock:
            clock.setattr(rows_module, "version_now", lambda at=now + ahead: at)
            await _stage_and_apply(repo, org, ns, monkeypatch, delta, ago)
    assert await repo.live_edges_for_path(org, ns, TS, "scip") == []
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["a"]) == {TS}


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["old", "new"])
async def test_a_symbol_moved_between_rounds_outlives_its_row_of_a_faster_clock(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """A build moves `app.moved` from `web/old.ts` to `web/new.ts`, which fall in two rounds
    of its delta, and the symbol's row is of a worker whose clock runs 2 s ahead. The key
    holds no path, so the row of each round competes with that one and with the other
    round's: the symbol ends at `web/new.ts`, whichever file comes first."""
    org, ns = unique_org("scip-ts-rounds"), "code-ts-rounds"
    old, new = "web/old.ts", "web/new.ts"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [old, new], _ago(180))
    now = time.time_ns()
    before = [_symbol_file(old, "app.moved")]
    moved = [ScipFile(path=old), _symbol_file(new, "app.moved")]
    for commit, files, ahead, ago in (
        (C1, before, 2_000_000_000, 120),
        (C2, moved if first == "old" else moved[::-1], 0, 60),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(rows_module, "version_now", lambda at=now + ahead: at)
            patch.setattr(scip_delta, "APPLY_ROUND_FILES", 1)
            delta = ScipDelta(commit=commit, files=files)
            await _stage_and_apply(repo, org, ns, monkeypatch, delta, ago)
    assert await _names(repo, org, ns, old) == set()
    assert await _names(repo, org, ns, new) == {"app.moved"}


@pytest.mark.asyncio
async def test_a_build_of_a_commit_built_before_is_the_last_of_the_files_it_kept(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`b` and its sibling `s`, both off `seed`, change only `web/tsconfig.json`, which
    resolves `web/app.ts`'s import to `lib.g`; `x`, past `b`, puts the config back. The
    builds apply as `seed`, `b`, `s`, `b` again, each finding the file as the one before
    left it from `b` on: the call's row names `b` still, but the newest row is `s`'s until
    `b`'s second build writes one again. `x`'s batch, built from `seed`, lists nothing, and
    marks the file, which still holds `b`'s call."""
    config = "web/tsconfig.json"
    root = tmp_path / "mirror"
    mapped = '{"compilerOptions": {"paths": {"lib": ["lib"]}}}\n'
    steps: list[tuple[str, Mapping[str, str | None]]] = [
        ("seed", {TS: "f()\n", config: "{}\n"}),
        ("b", {config: mapped}),
        ("x", {config: "{}\n"}),
    ]
    c = _commits(root, steps)
    _git(root, "checkout", "-q", "-b", "side", c["seed"])
    (root / config).write_text(mapped + "\n")
    _git(root, "commit", "-qam", "s")
    c["s"] = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "-q", "main")
    org, ns = unique_org("scip-ts-twice"), "code-ts-twice"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    blobs = {TS: _git(root, "rev-parse", f"{c['x']}:{TS}")}
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["x"], blobs)
    call = ScipEdge(from_qualified_name="app.f", to_qualified_name="lib.g", line=1)
    caller = ScipFile(path=TS, symbols=_symbol_file(TS, "app.f").symbols, edges=[call])
    for ago, delta in (
        (150, ScipDelta(commit=c["seed"], files=[_symbol_file(TS, "app.f")])),
        (130, ScipDelta(commit=c["b"], base=c["seed"], files=[caller])),
        (110, ScipDelta(commit=c["s"], base=c["seed"], files=[caller])),
        (90, ScipDelta(commit=c["b"], base=c["seed"], files=[caller])),
        (60, ScipDelta(commit=c["x"], base=c["seed"])),
    ):
        await _stage_and_apply(repo, org, ns, monkeypatch, delta, ago)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["x"]
    assert len(await repo.live_edges_for_path(org, ns, TS, "scip")) == 1
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["lagging", "written-since"])
async def test_a_late_batch_writes_no_edge_to_a_file_it_found_as_the_later_build_left_it(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, target: str
) -> None:
    """The late batch of `a` lists `web/extra.ts` with one call held on the kind of
    `target`, a function of another file, and `b`'s build, applied first, compiled the file
    to no row. A replica behind answers that it holds no `target`: read as it is stored,
    the call is an answer `b`'s build lacks, and the file is left, marked stale at `a`. Where
    `target` is written only after the batch compared the file, the two builds agree, and
    the batch writes nothing to it."""
    lib, extra = "web/lib.ts", "web/extra.ts"
    git_dir, c, blobs = _history(tmp_path, ["web/tsconfig.json", TS, lib, extra])
    org, ns = unique_org("scip-ts-held-late"), "code-ts-held-late"
    _entry(monkeypatch, org, ns, git_dir)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, lib, extra], _ago(180), c["b"], blobs["b"])
    function = ScipSymbol(qualified_name="target", kind="function", line_start=1, line_end=2)
    seeded = ScipDelta(commit=c["base"], files=[ScipFile(path=lib, symbols=[function])])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 150)
    built = ScipDelta(commit=c["b"], base=c["a"], files=[ScipFile(path=extra)])
    await _stage_and_apply(repo, org, ns, monkeypatch, built, 120)
    call = ScipEdge(from_qualified_name="extra", to_qualified_name="target", line=1)
    late = ScipDelta(commit=c["a"], base=c["base"], files=[ScipFile(path=extra, held_edges=[call])])
    kinds, reads = CodeRepo.scip_kinds_for_keys, 0

    async def answers(self: CodeRepo, *args: Any) -> dict[tuple[str, str], str]:
        nonlocal reads
        reads += 1
        if reads == 1 and (target == "written-since" or not sequential_reads_active()):
            return {}
        return await kinds(self, *args)

    with monkeypatch.context() as patch:
        patch.setattr(CodeRepo, "scip_kinds_for_keys", answers)
        await _stage_and_apply(repo, org, ns, monkeypatch, late, 60)
    assert await repo.live_edges_for_path(org, ns, extra, "scip") == []
    marked = await repo.scip_stale_marks(org, ns, "typescript", value=c["a"])
    assert marked == ({extra} if target == "lagging" else set())


@pytest.mark.asyncio
async def test_a_late_batch_records_its_build_of_a_file_no_later_build_wrote(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` changes only `web/tsconfig.json`, which resolves `web/app.ts`'s import to
    `lib.g`, `b` puts the config back, and `c` changes only `pkg/c.ts`. The batches apply
    as `base`, `c`, `b`, `a`. The batch of `b`, late, lists `web/app.ts` with `base`'s rows,
    which no build after `b` wrote: it writes one of them again at `b`. The batch of `a`,
    late too, then finds the file written by a build after it and leaves it, without the
    call, marked stale at `a`."""
    lib, other, config = "web/lib.ts", "pkg/c.ts", "web/tsconfig.json"
    root = tmp_path / "mirror"
    c = _commits(
        root,
        [
            ("base", {TS: "f()\n", lib: "// lib\n", other: "// base\n", config: "{}\n"}),
            ("a", {config: '{"compilerOptions": {"paths": {"lib": ["lib"]}}}\n'}),
            ("b", {config: "{}\n"}),
            ("c", {other: "// c\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-late-restamp"), "code-ts-late-restamp"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [TS, lib, other]
    blobs = {p: _git(root, "rev-parse", f"{c['c']}:{p}") for p in paths}
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180), c["c"], blobs)
    plain = [_symbol_file(TS, "app.f"), _symbol_file(lib, "lib.g")]
    seeded = ScipDelta(commit=c["base"], files=[*plain, _symbol_file(other, "c.c")])
    await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 150)
    later = ScipDelta(commit=c["c"], base=c["b"], files=[_symbol_file(other, "c.c")])
    await _stage_and_apply(repo, org, ns, monkeypatch, later, 120)
    restored = ScipDelta(commit=c["b"], base=c["a"], files=plain)
    await _stage_and_apply(repo, org, ns, monkeypatch, restored, 90)
    call = ScipEdge(from_qualified_name="app.f", to_qualified_name="lib.g", line=1)
    caller = ScipFile(path=TS, symbols=_symbol_file(TS, "app.f").symbols, edges=[call])
    late = ScipDelta(commit=c["a"], base=c["base"], files=[caller, _symbol_file(lib, "lib.g")])
    await _stage_and_apply(repo, org, ns, monkeypatch, late, 60)
    assert await repo.live_edges_for_path(org, ns, TS, "scip") == []
    assert await repo.scip_stale_paths(org, ns, paths) == {TS}
    assert TS in await repo.scip_stale_marks(org, ns, "typescript", value=c["a"])


@pytest.mark.asyncio
async def test_a_late_batch_leaves_a_file_whose_symbol_a_later_build_wrote_at_another_path(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` declares `p.Moved` in `p/old.go`, and `b` moves it to `p/new.go` in the same
    package and deletes `p/old.go`. The build of `b` wrote the symbol's row at the new
    path, under the key the old one holds (its name and signature), so a late batch of
    `a` that lists `p/old.go` would replace it. The batch finds the key's row a later
    build wrote and leaves the file, marked stale at `a`: the symbol stays at
    `p/new.go`."""
    old, new = "p/old.go", "p/new.go"
    root = tmp_path / "mirror"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    c: dict[str, str] = {}
    for name in ("base", "a", "b"):
        (root / "p").mkdir(exist_ok=True)
        if name == "b":
            (root / old).unlink()
            (root / new).write_text("package p\n\nfunc Moved() {}\n")
        else:
            (root / old).write_text(f"package p\n\n// {name}\nfunc Moved() {{}}\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", name)
        c[name] = _git(root, "rev-parse", "HEAD")
    org, ns = unique_org("scip-go-moved"), "code-go-moved"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [new], _ago(180), c["b"])

    def moved(path: str) -> ScipFile:
        return ScipFile(path=path, symbols=[ScipSymbol(qualified_name="p.Moved", line_start=3)])

    built = ScipDelta(commit=c["b"], files=[moved(new)], deleted_files=[old])
    await _stage(repo, org, ns, built, producer="go")
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert (await _names(repo, org, ns, new), await _names(repo, org, ns, old)) == (
        {"p.Moved"},
        set(),
    )
    await _stage(repo, org, ns, ScipDelta(commit=c["a"], files=[moved(old)]), producer="go")
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, "scip_commit_go") == c["a"]
    assert await _names(repo, org, ns, new) == {"p.Moved"}
    assert await _names(repo, org, ns, old) == set()
    assert old in await repo.scip_stale_marks(org, ns, "go", value=c["a"])


@pytest.mark.asyncio
async def test_a_late_batch_whose_record_abbreviates_its_commit_is_late_by_the_whole_one(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """As in the unchanged-rows case, the build of `b` wrote `web/app.ts` without the call
    that `a`'s configuration resolves. The batch of `a` then names its commit by its first
    12 hex digits in its record and in full in its delta, both spellings the upload takes:
    its order and its move take the whole commit, so it is late, leaves the file, marked
    stale at `a`, and moves the watermark to the whole `a`; its record keeps the upload's
    spelling."""
    git_dir, c, blobs = _history(tmp_path, ["web/tsconfig.json", TS])
    org, ns = unique_org("scip-ts-short"), "code-ts-short"
    _entry(monkeypatch, org, ns, git_dir)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["b"], blobs["b"])
    plain = ScipDelta(commit=c["base"], files=[_symbol_file(TS, "app.f")])
    await _stage(repo, org, ns, plain, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(150))
    rebuilt = ScipDelta(commit=c["b"], base=c["a"], files=[_symbol_file(TS, "app.f")])
    await _stage(repo, org, ns, rebuilt, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(120))
    call = ScipEdge(from_qualified_name="app.f", to_qualified_name="lib.g", line=1)
    caller = ScipFile(path=TS, symbols=_symbol_file(TS, "app.f").symbols, edges=[call])
    late = ScipDelta(commit=c["a"], base=c["base"], files=[caller])
    batch = await _stage(repo, org, ns, late, producer="scip-typescript", commit_sha=c["a"][:12])
    await _apply_uploads(org, monkeypatch, _ago(60))
    record = await repo.get_scip_batch(org, ns, batch) or {}
    assert (record.get("status"), sha_text(record.get("commit_sha"))) == ("applied", c["a"][:12])
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert await repo.live_edges_for_path(org, ns, TS, "scip") == []
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["a"]) == {TS}
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}


@pytest.mark.asyncio
async def test_a_batch_whose_base_the_watermark_has_not_reached_leaves_the_window_between_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The watermark is at `base`, and the fast tier indexed `web/app.ts` at `a`, which
    changed it. The batch of `b`, built from `a`, applies before the batch of `a`, as a
    producer's jobs can finish out of order: its window does not hold `web/app.ts`, whose
    compiler rows are still `base`'s, so the file reads stale, marked at `b`, until the
    late batch of `a` applies it. `web/b.ts` keeps the rows `b`'s build wrote for its
    bytes. A pass whose read of the window fails leaves the batch pending."""
    from server.code.app.index import gitrepo

    other = "web/b.ts"
    root = tmp_path / "mirror"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    c: dict[str, str] = {}
    for name, paths in (("base", [TS, other]), ("a", [TS]), ("b", [other])):
        for path in paths:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(f"// {name}\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", name)
        c[name] = _git(root, "rev-parse", "HEAD")
    org, ns = unique_org("scip-ts-gap"), "code-ts-gap"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()

    def blob(name: str, path: str) -> dict[str, str]:
        return {path: _git(root, "rev-parse", f"{c[name]}:{path}")}

    for path in (TS, other):
        _fast_tier_writes(ch_client, org, ns, [path], _ago(180), c["base"], blob("base", path))
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(TS, "app"), _symbol_file(other, "b")])
    await _stage(repo, org, ns, seeded, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(150))
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(140), c["a"], blob("a", TS))
    _fast_tier_writes(ch_client, org, ns, [other], _ago(130), c["b"], blob("b", other))
    later = ScipDelta(commit=c["b"], base=c["a"], files=[_symbol_file(other, "b.b")])
    await _stage(repo, org, ns, later, producer="scip-typescript")

    async def timed_out(*_args: Any, **_kw: Any) -> list[str]:
        raise gitrepo.GitTimedOut("git diff timed out")

    result = scip_apply.CodeScipApplyResult()
    with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
        patch.setattr(gitrepo, "diff_name_only", timed_out)
        await scip_apply._run(result)
    assert (result.batches_held, result.batches_applied) == (1, 0)  # its window unread
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["base"]
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["b"]
    assert await _names(repo, org, ns, TS) == {"app"}
    assert await repo.scip_stale_paths(org, ns, [TS, other]) == {TS}
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["b"]) == {TS}
    files = [_symbol_file(TS, "app.a")]
    await _stage(
        repo,
        org,
        ns,
        ScipDelta(commit=c["a"], base=c["base"], files=files),
        producer="scip-typescript",
    )
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert await _names(repo, org, ns, TS) == {"app.a"}
    assert await repo.scip_stale_paths(org, ns, [TS, other]) == set()


@pytest.mark.asyncio
async def test_a_batch_after_a_late_move_back_reads_the_kept_build_s_files_against_its_commit(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`a` changes `web/x.ts`, `b` changes `web/y.ts` and `c` changes `web/z.ts`. The batch of
    `b`, built from `a`, applies first; the late batch of `a` then applies `web/x.ts` and
    moves the watermark back to `a`, keeping `b`. The batch of `c`, built from `b`, finds
    `web/y.ts` changed between the watermark's commit and its base, but `b`'s build wrote
    the file's rows for the bytes `c` keeps: it marks none of the window."""
    paths = {"a": "web/x.ts", "b": "web/y.ts", "c": "web/z.ts"}
    root = tmp_path / "mirror"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    c: dict[str, str] = {}
    for name in ("base", "a", "b", "c"):
        for at, path in paths.items():
            if name in ("base", at):
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(f"// {name}\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", name)
        c[name] = _git(root, "rev-parse", "HEAD")
    org, ns = unique_org("scip-ts-kept"), "code-ts-kept"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    files = list(paths.values())
    blobs = {p: _git(root, "rev-parse", f"{c['c']}:{p}") for p in files}
    _fast_tier_writes(ch_client, org, ns, files, _ago(180), c["c"], blobs)
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, "base") for p in files])
    await _stage(repo, org, ns, seeded, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(170))
    for name, base, at in (("b", "a", 150), ("a", "base", 120), ("c", "b", 90)):
        delta = ScipDelta(commit=c[name], base=c[base], files=[_symbol_file(paths[name], name)])
        await _stage(repo, org, ns, delta, producer="scip-typescript")
        await _apply_uploads(org, monkeypatch, _ago(at))
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["c"]
    assert {p: await _names(repo, org, ns, p) for p in files} == {
        paths["a"]: {"a"},
        paths["b"]: {"b"},
        paths["c"]: {"c"},
    }
    assert await repo.scip_stale_marks(org, ns, "typescript") == set()
    assert await repo.scip_stale_paths(org, ns, files) == set()


@pytest.mark.asyncio
async def test_a_batch_names_its_commit_and_base_in_any_case_and_an_abbreviated_base_waits_on_none(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The record holds the commit as `code.scip_ingest` writes it, lower-cased, and the
    delta as its producer sent it: an upper-case commit is the same commit, and the batch
    applies and moves the watermark to it. A base given as an abbreviated id, which the
    mirror's reads do not take, marks no window and leaves the batch to apply."""
    git_dir, c, _blobs = _history(tmp_path, [TS])
    org, ns = unique_org("scip-ts-cased"), "code-ts-cased"
    _entry(monkeypatch, org, ns, git_dir)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180))
    await _stage(
        repo,
        org,
        ns,
        ScipDelta(commit=c["base"], files=[_symbol_file(TS, "base")]),
        producer="scip-typescript",
    )
    await _apply_uploads(org, monkeypatch, _ago(150))
    delta = ScipDelta(commit=c["b"].upper(), base=c["a"][:7], files=[_symbol_file(TS, "b")])
    payload = delta.model_dump_json()
    batch = uuid.uuid4().hex
    await repo.insert_scip_part(
        org, ns, batch, 0, payload, hashlib.sha256(payload.encode()).hexdigest()
    )
    await repo.upsert_scip_batch(
        org,
        ns,
        batch,
        commit_sha=c["b"],
        base_sha=c["a"][:7],
        total_parts=1,
        producer="scip-typescript",
    )
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["b"]
    assert await _names(repo, org, ns, TS) == {"b"}


@pytest.mark.asyncio
async def test_the_module_batches_of_one_go_build_mark_none_of_each_other_s_window(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A producer's run at `head`, built from `base`, uploads a batch per module. The first
    to apply moves the watermark to `head`, and the second, from `base`, finds the commits
    between the watermark and its base to be its own window: the file the first wrote is
    that build's, and no file reads stale."""
    root = tmp_path / "mirror"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    c: dict[str, str] = {}
    for name in ("base", "head"):
        for p in (GO_A, GO_B):
            (root / p).parent.mkdir(parents=True, exist_ok=True)
            (root / p).write_text(f"package m\n// {name}\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", name)
        c[name] = _git(root, "rev-parse", "HEAD")
    blobs = {n: {p: _git(root, "rev-parse", f"{c[n]}:{p}") for p in (GO_A, GO_B)} for n in c}
    org, ns = unique_org("scip-go-modules"), "code-go-modules"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B], _ago(180), c["base"], blobs["base"])
    for p in (GO_A, GO_B):
        await _stage(repo, org, ns, ScipDelta(commit=c["base"], files=[_go_file(p)]), producer="go")
    await _apply_uploads(org, monkeypatch, _ago(120))
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B], _ago(60), c["head"], blobs["head"])
    for p in (GO_B, GO_A):
        delta = ScipDelta(commit=c["head"], base=c["base"], files=[_go_file(p)])
        await _stage(repo, org, ns, delta, producer="go")
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert await repo.get_state(org, ns, "scip_commit_go") == c["head"]
    assert await repo.scip_stale_marks(org, ns, "go") == set()
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B]) == set()


@pytest.mark.asyncio
async def test_a_batch_after_a_late_move_back_marks_a_kept_build_s_file_its_base_changed(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`b` and `c` change `web/y.ts`, and `d` changes `web/z.ts`. The batch of `b` applies
    first, the late batch of `a` moves the watermark back to `a`, keeping `b`, and the
    batch of `d`, built from `c`, applies before `c`'s: `web/y.ts` holds the rows `b`'s
    build wrote, of bytes `c` changed, so it reads stale, marked at `d`, until the late
    batch of `c` applies it."""
    y, z = "web/y.ts", "web/z.ts"
    root = tmp_path / "mirror"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    c: dict[str, str] = {}
    for name, path in (("base", None), ("a", "web/x.ts"), ("b", y), ("c", y), ("d", z)):
        for p in [path] if path else ["web/x.ts", y, z]:
            (root / p).parent.mkdir(parents=True, exist_ok=True)
            (root / p).write_text(f"// {name}\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", name)
        c[name] = _git(root, "rev-parse", "HEAD")
    org, ns = unique_org("scip-ts-kept-changed"), "code-ts-kept-changed"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    files = ["web/x.ts", y, z]

    def blob(name: str, path: str) -> dict[str, str]:
        return {path: _git(root, "rev-parse", f"{c[name]}:{path}")}

    for p in files:
        _fast_tier_writes(ch_client, org, ns, [p], _ago(180), c["base"], blob("base", p))
    _fast_tier_writes(ch_client, org, ns, [y], _ago(160), c["b"], blob("b", y))
    seeded = ScipDelta(commit=c["base"], files=[_symbol_file(p, "base") for p in files])
    await _stage(repo, org, ns, seeded, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(170))
    steps = (("b", "a", y, 150), ("a", "base", "web/x.ts", 130), ("d", "c", z, 110))
    for name, base, path, at in steps:
        delta = ScipDelta(commit=c[name], base=c[base], files=[_symbol_file(path, name)])
        await _stage(repo, org, ns, delta, producer="scip-typescript")
        await _apply_uploads(org, monkeypatch, _ago(at))
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["d"]
    assert await repo.scip_stale_marks(org, ns, "typescript", value=c["d"]) == {y}
    assert await repo.scip_stale_paths(org, ns, files) == {y}
    late = ScipDelta(commit=c["c"], base=c["b"], files=[_symbol_file(y, "c")])
    await _stage(repo, org, ns, late, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(90))
    assert await _names(repo, org, ns, y) == {"c"}
    assert await repo.scip_stale_paths(org, ns, files) == set()


@pytest.mark.asyncio
async def test_a_late_batch_whose_read_of_the_later_rows_fails_waits(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The build of `b` wrote `web/app.ts`, and a late batch of `a` reads which of the
    file's rows a later build wrote: where that read of the mirror times out, the batch
    writes none of the file's rows, marks it stale and stays pending, and the next pass
    leaves the file as `b`'s build wrote it."""
    from server.code.app.index import gitrepo

    git_dir, c, blobs = _history(tmp_path, ["web/tsconfig.json", TS])
    org, ns = unique_org("scip-ts-late-unread"), "code-ts-late-unread"
    _entry(monkeypatch, org, ns, git_dir)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["b"], blobs["b"])
    built = ScipDelta(commit=c["b"], files=[_symbol_file(TS, "app.f")])
    await _stage(repo, org, ns, built, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(120))
    call = ScipEdge(from_qualified_name="app.f", to_qualified_name="lib.g", line=1)
    caller = ScipFile(path=TS, symbols=_symbol_file(TS, "app.f").symbols, edges=[call])
    late = await _stage(
        repo, org, ns, ScipDelta(commit=c["a"], files=[caller]), producer="scip-typescript"
    )

    async def timed_out(*_args: Any, **_kw: Any) -> set[str]:
        raise gitrepo.GitTimedOut("git cat-file timed out")

    result = scip_apply.CodeScipApplyResult()
    with own_scip_batches(monkeypatch, org), monkeypatch.context() as patch:
        patch.setattr(gitrepo, "not_contained", timed_out)
        patch.setattr(store_base, "_now", lambda: _ago(60))
        patch.setattr(scip_apply, "naive_utc_now_seconds", lambda: _ago(60))
        await scip_apply._run(result)
    assert (result.batches_held, result.batches_failed) == (1, 0)
    assert (await repo.get_scip_batch(org, ns, late) or {}).get("status") == "pending"
    assert await repo.live_edges_for_path(org, ns, TS, "scip") == []
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}
    await _apply_uploads(org, monkeypatch, _ago(30))
    assert (await repo.get_scip_batch(org, ns, late) or {}).get("status") == "applied"
    assert await repo.live_edges_for_path(org, ns, TS, "scip") == []
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}


@pytest.mark.asyncio
async def test_a_batch_whose_record_names_no_commit_is_refused_and_moves_nothing(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upload's record may name no commit (`code.scip_ingest` takes an empty
    `commit_sha`), and the batch's move would then clear its tier's watermark: the batch
    is recorded failed, naming that, and writes no row."""
    org, ns = unique_org("scip-ts-uncommitted"), "code-ts-uncommitted"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180))
    await _stage(
        repo,
        org,
        ns,
        ScipDelta(commit=C1, files=[_symbol_file(TS, "a")]),
        producer="scip-typescript",
    )
    await _apply_uploads(org, monkeypatch, _ago(120))
    delta = ScipDelta(commit=C2, files=[_symbol_file(TS, "b")])
    payload = delta.model_dump_json()
    batch = uuid.uuid4().hex
    digest = hashlib.sha256(payload.encode()).hexdigest()
    await repo.insert_scip_part(org, ns, batch, 0, payload, digest)
    await repo.upsert_scip_batch(
        org, ns, batch, commit_sha="", total_parts=1, producer="scip-typescript"
    )
    result = scip_apply.CodeScipApplyResult()
    with own_scip_batches(monkeypatch, org):
        await scip_apply._run(result)
    assert result.batches_failed == 1
    status = await repo.get_scip_batch(org, ns, batch) or {}
    assert status.get("status") == "failed"
    assert "names no commit_sha" in str(status.get("error"))
    assert await repo.get_state(org, ns, "scip_commit_ts") == C1
    assert await _names(repo, org, ns, TS) == {"a"}


@pytest.mark.asyncio
async def test_a_batch_whose_base_no_mirror_here_holds_marks_every_file_it_does_not_list(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The watermark is at `base` and a batch of `b` names a base the mirror here does not
    hold: nothing reads the window between, which may have moved the rows of any file, so
    the batch marks the one it does not list with that window, and applies."""
    git_dir, c, _blobs = _history(tmp_path, [TS, "web/b.ts"])
    org, ns = unique_org("scip-ts-unheld-base"), "code-ts-unheld-base"
    _entry(monkeypatch, org, ns, git_dir)
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, "web/b.ts"], _ago(180))
    seeded = ScipDelta(
        commit=c["base"], files=[_symbol_file(TS, "app"), _symbol_file("web/b.ts", "b")]
    )
    await _stage(repo, org, ns, seeded, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(150))
    later = ScipDelta(commit=c["b"], base="e" * 40, files=[_symbol_file("web/b.ts", "b.b")])
    batch = await _stage(repo, org, ns, later, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["b"]
    window = f"window:{c['base']}..{'e' * 40}"
    assert await repo.scip_stale_marks(org, ns, "typescript", value=window) == {TS}
    assert await repo.scip_stale_paths(org, ns, [TS, "web/b.ts"]) == {TS}


@pytest.mark.asyncio
@pytest.mark.parametrize("spelled", [40, 12], ids=["whole", "abbreviated-first"])
async def test_a_batch_past_a_window_no_mirror_reads_marks_no_file_of_its_own_commit_s_build(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spelled: int
) -> None:
    """A Go producer's run at `b`, which the mirror here has not fetched, built from a base
    no mirror holds, uploads a batch per module. The first past the unread window marks
    every file it does not list; the second finds the watermark at its own commit, by
    whichever spelling the first gave it, so the file the first wrote is that build's, and
    stays unmarked."""
    git_dir, c, _blobs = _history(tmp_path, [GO_A, GO_B])
    behind = _behind(Path(git_dir).parent, c["a"])
    org, ns = unique_org("scip-go-unheld-base"), "code-go-unheld-base"
    _entry(monkeypatch, org, ns, str(behind))
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B, "c/z.go"], _ago(180))
    await _upload(repo, org, ns, c["base"], GO_A, GO_B, "c/z.go")
    await _apply_uploads(org, monkeypatch, _ago(150))
    for path, commit in ((GO_A, c["b"][:spelled]), (GO_B, c["b"])):
        delta = ScipDelta(commit=commit, base="e" * 40, files=[_go_file(path)])
        await _stage(repo, org, ns, delta, producer="go")
        await _apply_uploads(org, monkeypatch, _ago(120))
    assert await repo.get_state(org, ns, "scip_commit_go") == c["b"]
    assert await repo.scip_stale_marks(org, ns, "go") == {"c/z.go"}


@pytest.mark.asyncio
async def test_a_batch_whose_base_spells_out_the_watermark_s_commit_marks_nothing(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No mirror is on this host, and the watermark holds `a` by the 12-character id its
    upload gave. The next batch ran from `a`, which it names whole: no window lies between,
    so it marks no file."""
    _git_dir, c, _blobs = _history(tmp_path, [TS, "web/b.ts"])
    org, ns = unique_org("scip-ts-short-base"), "code-ts-short-base"
    _entry(monkeypatch, org, ns, str(tmp_path / "none.git"))
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, "web/b.ts"], _ago(180))
    both = [_symbol_file(TS, "app"), _symbol_file("web/b.ts", "b")]
    for minutes, delta in (
        (150, ScipDelta(commit=c["a"][:12], files=both)),
        (120, ScipDelta(commit=c["b"], base=c["a"], files=both[:1])),
    ):
        await _stage(repo, org, ns, delta, producer="scip-typescript")
        await _apply_uploads(org, monkeypatch, _ago(minutes))
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["b"]
    assert await repo.scip_stale_marks(org, ns, "typescript") == set()
    assert await repo.scip_stale_paths(org, ns, [TS, "web/b.ts"]) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("mirror", ["read", "behind", "none"])
async def test_the_batch_before_the_watermark_s_ends_its_window_s_marks_with_no_mirror(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mirror: str
) -> None:
    """The batch of `b`, built from `a`, applies before `a`'s own, whose window it marks as
    unknown where the mirror here has fetched neither, or there is none. The batch of `a`
    ends those marks. The watermark's detail says `b`'s build ran from `a`, so of the files
    `a`'s batch does not list it marks only the one that build wrote, and once `b`'s batch
    applies again no file is stale, though no mirror ordered the two."""
    root, other, third = tmp_path / "mirror", "pkg/b.ts", "lib/c.ts"
    c = _commits(
        root,
        [
            ("seed", {TS: "// app\n", other: "// b\n", third: "// c\n"}),
            ("a", {TS: "// app 2\n"}),
            ("b", {other: "// b 2\n"}),
        ],
    )
    git_dir = {"read": root / ".git", "none": tmp_path / "none.git"}.get(mirror)
    org, ns = unique_org("scip-ts-unordered"), "code-ts-unordered"
    _entry(monkeypatch, org, ns, str(git_dir or _behind(root, c["seed"])))
    repo = await _repo()
    paths = [TS, other, third]
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180))
    stale = []
    for minutes, commit, base, files in (
        (150, "seed", "", paths),
        (120, "b", "a", [other]),
        (90, "a", "seed", [TS]),
        (60, "b", "a", [other]),
    ):
        listed = [_symbol_file(p, f"{p}@{commit}") for p in files]
        delta = ScipDelta(commit=c[commit], base=c.get(base, ""), files=listed)
        await _stage(repo, org, ns, delta, producer="scip-typescript")
        await _apply_uploads(org, monkeypatch, _ago(minutes))
        stale.append(await repo.scip_stale_paths(org, ns, paths))
    if mirror == "read":  # the window changed `web/app.ts` alone, and the late move keeps `b`
        assert stale == [set(), {TS}, set(), set()]
    else:
        assert stale == [set(), {TS, third}, {other}, set()]


@pytest.mark.asyncio
@pytest.mark.parametrize("mirror", ["read", "pruned", "none"])
async def test_a_batch_a_rewrite_dropped_marks_the_files_the_build_past_it_wrote(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mirror: str
) -> None:
    """`b`'s build ran from `a`, wrote `pkg/b.ts`, which `b` changes, and `lib/imp.ts`,
    whose calls moved with it, its bytes kept. A push replaced `a`, so `main` runs `seed`,
    `b`, and `a`'s batch applies after `b`'s: no ancestry tells it is late, whether the
    mirror still holds `a`, has pruned it or is not here. Its move takes the watermark to
    `a`, where both files hold the rows of `b`: both read stale, and `lib/c.ts` does not."""
    root, other, moved, third = tmp_path / "mirror", "pkg/b.ts", "lib/imp.ts", "lib/c.ts"
    paths = [TS, other, moved, third]
    c = _commits(root, [("seed", {p: f"// {p}\n" for p in paths}), ("a", {TS: "// app 2\n"})])
    _git(root, "checkout", "-q", "-B", "main", c["seed"])
    (root / other).write_text("// b 2\n")
    _git(root, "commit", "-qam", "b")
    c["b"] = _git(root, "rev-parse", "HEAD")
    if mirror != "read":  # `_behind` keeps what `main` reaches alone
        git_dir = _behind(root, c["b"]) if mirror == "pruned" else tmp_path / "none.git"
    else:
        git_dir = root / ".git"
    org, ns = unique_org("scip-ts-rewritten"), "code-ts-rewritten"
    _entry(monkeypatch, org, ns, str(git_dir))
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180))
    for minutes, commit, base, files in (
        (150, "seed", "", paths),
        (120, "b", "a", [other, moved]),
        (90, "a", "seed", [TS]),
    ):
        listed = [_symbol_file(p, f"{p}@{commit}") for p in files]
        delta = ScipDelta(commit=c[commit], base=c.get(base, ""), files=listed)
        await _stage(repo, org, ns, delta, producer="scip-typescript")
        await _apply_uploads(org, monkeypatch, _ago(minutes))
    entry = await repo.get_state_entry(org, ns, "scip_commit_ts") or {}
    assert (entry["value"], moved_detail_of(entry["detail"])[2]) == (c["a"], "")
    assert await repo.scip_stale_paths(org, ns, paths) == {other, moved}


# Commits after `seed` (a name, the one before it and the file it changes; a name that starts
# with `=` puts back `seed`'s text), then the batches that apply (commit, base and the files
# their build wrote), and the files that read stale after the last. A build that writes
# `lib/imp.ts` moved its rows while its bytes stayed, as those of a file that imports a changed
# one. A file's rows are its batch's own, but for one named with the rows it gets (`path=rows`).
_OTHER, _IMP, _THIRD = "pkg/b.ts", "lib/imp.ts", "lib/c.ts"
_FOUR = [TS, _OTHER, _IMP, _THIRD]
_TWO = [("a", "seed", _THIRD), ("b", "a", _OTHER)]
_STRAYS: dict[str, tuple[list[tuple[str, str, str]], list[tuple[str, str, list[str]]], set[str]]]
_STRAYS = {
    # a push replaced `b` with `x`, both built from `a`, whose own file stays
    "sibling": (
        [*_TWO, ("x", "a", TS)],
        [("a", "seed", [_THIRD]), ("b", "a", [_OTHER, _IMP]), ("x", "a", [TS])],
        {_OTHER, _IMP},
    ),
    # it replaced both, and the first one's build wrote `lib/imp.ts`
    "two-dropped": (
        [*_TWO, ("x", "seed", TS)],
        [("a", "seed", [_THIRD, _IMP]), ("b", "a", [_OTHER]), ("x", "seed", [TS])],
        {_OTHER, _IMP, _THIRD},
    ),
    # it dropped `a`, which `b`'s build ran from; `h`'s late batch keeps `b`, `a`'s follows
    "late-between": (
        [("h", "seed", _THIRD), ("a", "h", TS), ("b", "h", _OTHER)],
        [("b", "a", [_OTHER, _IMP]), ("h", "seed", [_THIRD]), ("a", "h", [TS])],
        {_OTHER, _IMP},
    ),
    # as above, but `b`'s build and the last batch's ran from `h`, and `b` was dropped
    "late-between-sibling": (
        [("h", "seed", _THIRD), ("b", "h", _OTHER), ("x", "h", TS)],
        [("b", "h", [_OTHER, _IMP]), ("h", "seed", [_THIRD]), ("x", "h", [TS])],
        {_OTHER, _IMP},
    ),
    # the jobs of `a` and `x` both ran from `seed`, and `x` puts back what `a` changed
    "put-back": (
        [("a", "seed", _OTHER), ("=", "a", _OTHER), ("x", "=", TS)],
        [("a", "seed", [_OTHER, _IMP]), ("x", "seed", [TS])],
        {_OTHER, _IMP},
    ),
    # nothing was dropped: a full run at `a` landed while the job from `seed` to `x` ran
    "none-dropped": (
        [("a", "seed", _THIRD), ("x", "a", TS)],
        [("a", "", _FOUR), ("x", "seed", [TS, _THIRD])],
        set(),
    ),
    # `x`'s build ran from the `b` it replaced and listed what moved between them, so the rows
    # of `b` it left hold at `x`, and past it: `q`, which puts back what `p` changed, leaves them
    "built-from-it": (
        [
            ("b", "seed", _OTHER),
            ("x", "seed", TS),
            ("p", "x", _THIRD),
            ("=", "p", _THIRD),
            ("q", "=", TS),
        ],
        [
            ("b", "seed", [_OTHER, _IMP]),
            ("x", "b", [TS, _OTHER]),
            ("p", "x", [_THIRD]),
            ("q", "x", [TS]),
        ],
        {_THIRD},
    ),
    # so do they where `d`, built from `b` too, applied first and was dropped with it
    "two-built-from-it": (
        [("b", "seed", _OTHER), ("d", "seed", TS), ("x", "seed", _THIRD)],
        [("b", "seed", [_OTHER, _IMP]), ("d", "b", [_OTHER, TS]), ("x", "b", [_OTHER, _THIRD])],
        {TS},
    ),
    # so do they where `a`'s late batch lands between the two and keeps `b`; it leaves
    # `web/app.ts`, which `b`'s build wrote, stale at `a`, as any late batch does
    "built-from-the-kept": (
        [("a", "seed", TS), ("b", "a", _OTHER), ("x", "a", _THIRD)],
        [("b", "seed", [TS, _OTHER, _IMP]), ("a", "seed", [TS]), ("x", "b", [_OTHER, _THIRD])],
        {TS},
    ),
    # a push back to `x`, whose batch, built from `b`, is late and keeps `b`: `w` follows `x`
    "pushed-back": (
        [("x", "seed", TS), ("b", "x", _OTHER), ("w", "x", _THIRD)],
        [("x", "seed", [TS]), ("b", "", _FOUR), ("x", "b", [_OTHER]), ("w", "x", [_THIRD])],
        {_OTHER},
    ),
    # `b`'s build ran from `x`, and it and `x`'s listed `lib/imp.ts`, whose rows stayed, as a
    # C++ build lists each file that includes a changed header
    "pushed-back-with-a-file-both-found-alike": (
        [("x", "seed", TS), ("b", "x", _OTHER), ("w", "x", _THIRD)],
        [
            ("x", "seed", [TS, f"{_IMP}=one"]),
            ("b", "x", [_OTHER, f"{_IMP}=one"]),
            ("x", "b", [_OTHER, f"{_IMP}=one"]),
            ("w", "x", [_THIRD]),
        ],
        {_OTHER},
    ),
    # so do they where the dropped commits also added a path, which can move any export
    "pushed-back-past-a-new-path": (
        [("x", "seed", TS), ("m", "x", "README.md"), ("b", "m", _OTHER), ("w", "x", _THIRD)],
        [("x", "seed", [TS]), ("b", "", _FOUR), ("x", "b", [_OTHER]), ("w", "x", [_THIRD])],
        {_OTHER},
    ),
    # but `b`'s build and `w`'s both ran from `seed`, and `w` puts back what `x` changed
    "pushed-back-and-put-back": (
        [("x", "seed", _OTHER), ("b", "x", _THIRD), ("=", "x", _OTHER), ("w", "=", TS)],
        [("b", "seed", [_OTHER, _THIRD, _IMP]), ("x", "b", [_THIRD]), ("w", "seed", [TS])],
        {_OTHER, _IMP, _THIRD},
    ),
    # `w`'s build ran from the dropped `b`, where the rows hold too, though the window from
    # `x` to `b` added a path; `pkg/b.ts` keeps the mark `x`'s late batch gave it
    "pushed-back-and-built-from-the-dropped": (
        [("x", "seed", TS), ("m", "x", "README.md"), ("b", "m", _OTHER), ("w", "b", _THIRD)],
        [("x", "seed", [TS]), ("b", "x", [_OTHER]), ("x", "b", [_OTHER]), ("w", "b", [_THIRD])],
        {_OTHER},
    ),
    # so do those the full run at `seed` wrote where the push went back to `seed` itself
    "pushed-back-to-the-full-run": (
        [("b", "seed", _OTHER), ("w", "seed", _THIRD)],
        [("b", "seed", [_OTHER]), ("seed", "b", [_OTHER]), ("w", "b", [_OTHER, _THIRD])],
        set(),
    ),
    # but `x`'s late batch wrote `lib/imp.ts`, which `b`'s build, over the window from
    # `seed`, did not list, and `w`, which holds `b`'s text, does not list it either
    "pushed-back-and-built-from-the-dropped-past-a-change": (
        [("x", "seed", _OTHER), ("=", "x", _OTHER), ("b", "=", "README.md"), ("w", "b", TS)],
        [("b", "seed", []), ("x", "b", [_OTHER, _IMP]), ("w", "b", [TS])],
        {_OTHER, _IMP},
    ),
    # a push back to the commit the watermark's build ran from, which had added a path: its
    # batch, built from `a`, leaves what `b` wrote
    "pushed-back-to-where-the-last-ran-from": (
        [("a", "seed", _OTHER), ("b", "a", "README.md")],
        [("a", "seed", [_OTHER, _IMP]), ("b", "seed", [_OTHER, _IMP]), ("seed", "a", [_OTHER])],
        {_OTHER, _IMP},
    ),
    # a second push then drops `x` and the `b` it kept: `w`'s build and `b`'s ran from `seed`,
    # where the rows both left hold, though the way back from `x` removes a path
    "pushed-back-and-dropped": (
        [("x", "seed", "README.md"), ("b", "x", _OTHER), ("w", "seed", _THIRD)],
        [("b", "seed", [_OTHER, _IMP]), ("x", "b", [_OTHER]), ("w", "seed", [_THIRD])],
        {_OTHER, _IMP},
    ),
    # past a push back, `z` applies before the `w` it ran from. What `b` wrote and `x` left, or
    # found alike, holds at `w` too, though the way back from the dropped `b` removes a path
    "pushed-back-past-an-unbuilt-window": (
        [
            ("x", "seed", TS),
            ("m", "x", "README.md"),
            ("n", "m", _IMP),
            ("b", "n", _OTHER),
            ("w", "x", _THIRD),
            ("z", "w", _OTHER),
        ],
        [
            ("b", "seed", [TS, _OTHER, f"{_IMP}=two"]),
            ("x", "b", [_OTHER, f"{_IMP}=two"]),
            ("z", "w", [_OTHER]),
        ],
        {_THIRD},
    ),
    # as above, but `w` adds a path, so each file `z` does not list is marked with the window
    # from `x`, and `w`'s batch, late then, ends the marks
    "pushed-back-past-a-window-built-late": (
        [
            ("x", "seed", TS),
            ("b", "x", "README.md"),
            ("w", "x", "NOTES.md"),
            ("z", "w", _OTHER),
        ],
        [("b", "seed", [TS]), ("x", "b", []), ("z", "w", [_OTHER]), ("w", "x", [])],
        set(),
    ),
    # a push back past the watermark's commit: `l`'s build and `x`'s both ran from `k`, so
    # `x`'s batch does not list what `l` moved
    "pushed-back-past-the-last": (
        [("x", "seed", TS), ("k", "x", _OTHER), ("l", "k", _THIRD)],
        [("k", "seed", [TS, _OTHER]), ("l", "k", [_THIRD, _IMP]), ("x", "k", [_OTHER])],
        {_OTHER, _IMP, _THIRD},
    ),
    # as above, but `m`'s build applied after `l`'s, and `l`'s moved `lib/imp.ts`
    "pushed-back-past-the-last-two": (
        [("x", "seed", TS), ("k", "x", _OTHER), ("l", "k", _THIRD), ("m", "l", TS)],
        [
            ("k", "seed", [TS, _OTHER]),
            ("l", "k", [_THIRD, _IMP]),
            ("m", "l", [TS]),
            ("x", "k", [_OTHER]),
        ],
        set(_FOUR),
    ),
    # `h`'s late batch kept `b`, which also added a path, and both ran from `h`
    "late-between-sibling-past-a-new-path": (
        [("h", "seed", TS), ("m", "h", "README.md"), ("b", "m", _OTHER), ("x", "h", TS)],
        [("b", "h", [_OTHER, _IMP]), ("h", "seed", [TS]), ("x", "h", [TS])],
        {_OTHER, _IMP},
    ),
    # every job ran from `seed`: `a`'s late batch finds `pkg/b.ts` as `b`'s build wrote it, so
    # no row of the file names `a`, and `=d` holds `seed`'s text of it
    "put-back-past-a-late-batch-that-agrees": (
        [("a", "seed", _OTHER), ("b", "a", _THIRD), ("=c", "b", _OTHER), ("=d", "=c", _THIRD)],
        [
            ("b", "seed", [f"{_OTHER}=two", _THIRD]),
            ("=c", "seed", [_THIRD]),
            ("a", "seed", [f"{_OTHER}=two"]),
            ("=d", "seed", []),
        ],
        {_OTHER, _THIRD},
    ),
    # the dropped commits of a sibling also added a path, which can move any export
    "sibling-past-a-new-path": (
        [("a", "seed", _THIRD), ("m", "a", "README.md"), ("b", "m", _OTHER), ("x", "a", TS)],
        [("a", "seed", [_THIRD]), ("b", "a", [_OTHER, _IMP]), ("x", "a", [TS])],
        {_OTHER, _IMP},
    ),
    # `x` wrote again what the dropped `b` wrote; a second push then drops `w`
    "built-since": (
        [("b", "seed", _OTHER), ("x", "seed", TS), ("w", "x", _THIRD), ("z", "x", TS)],
        [
            ("b", "seed", [_OTHER, _IMP]),
            ("x", "b", [TS, _OTHER, _IMP]),
            ("w", "x", [_THIRD]),
            ("z", "x", [TS]),
        ],
        {_THIRD},
    ),
    # a second batch of one commit, from the same base, leaves what the first wrote
    "same-commit": (
        [("x", "seed", TS)],
        [("x", "seed", [TS, _IMP]), ("x", "seed", [_THIRD])],
        set(),
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("shape", "mirror"),
    [
        *((shape, "read") for shape in _STRAYS),
        ("sibling", "unfetched"),
        ("put-back", "unfetched"),
        ("none-dropped", "unfetched"),
        ("sibling", "none"),
        ("pushed-back", "pruned"),
        ("pushed-back-past-an-unbuilt-window", "pruned"),
    ],
)
async def test_a_batch_marks_the_files_whose_last_build_it_does_not_vouch_for(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, shape: str, mirror: str
) -> None:
    """A build of `_STRAYS` can move the rows of `lib/imp.ts`, though no window's diff names it. It
    reads stale once a batch that does not list it moves the watermark to a commit without
    the change that moved it, and stays current where the commit has that change, whether
    the mirror holds the last batch's commit or has yet to fetch it, or has pruned by then
    each commit that one does not follow."""
    root = tmp_path / "mirror"
    commits, steps, stale = _STRAYS[shape]
    c = _commits(root, [("seed", {p: f"// {p}\n" for p in _FOUR} | {"package.json": "{}"})])
    for name, onto, path in commits:
        _git(root, "checkout", "-q", "-B", "main", c[onto])
        (root / path).write_text(f"// {path if name.startswith('=') else name}\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", name)
        c[name] = _git(root, "rev-parse", "HEAD")
        _git(root, "branch", f"at-{len(c)}")  # a clone then holds it, dropped or not
    git_dir = root / ".git"
    if mirror == "unfetched":
        _git(root, "branch", "-q", "-D", f"at-{len(c)}")
        git_dir = _behind(root, c[steps[-2][0]])
    if mirror == "none":
        git_dir = tmp_path / "none.git"
    org, ns = unique_org("scip-ts-stray"), "code-ts-stray"
    _entry(monkeypatch, org, ns, str(git_dir))
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, _FOUR, _ago(180))
    for step, (name, base, files) in enumerate([("seed", "", _FOUR), *steps]):
        if mirror == "pruned" and step == len(steps):
            _git(root, "branch", "-q", "-D", *(f"at-{n}" for n in range(2, len(c) + 1)))
            _entry(monkeypatch, org, ns, str(_behind(root, c[name])))
        named = [f.partition("=") for f in files]
        listed = [_symbol_file(p, rows or f"{p}@{step}") for p, _, rows in named]
        delta = ScipDelta(commit=c[name], base=c.get(base, ""), files=listed)
        await _stage_and_apply(repo, org, ns, monkeypatch, delta, 150 - 20 * step)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c[steps[-1][0]]
    assert await repo.scip_stale_paths(org, ns, _FOUR) == stale


@pytest.mark.asyncio
async def test_each_go_module_s_batch_of_a_push_back_leaves_what_the_first_found(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`b` changes `a/go.mod` and `b/y.go`, and `l` changes `a/go.mod` again. A push back to
    `seed`, whose job ran from `b`, uploads a batch per module: module `a`'s lists `a/x.go`,
    whose rows stayed throughout, and module `b`'s lists `b/y.go`, which it leaves stale, as
    `b`'s build wrote it. The second moves the watermark to the commit it already holds, so it
    marks nothing the first left, though `l`'s build is the last that wrote `a/x.go`."""
    x, y, mod = "a/x.go", "b/y.go", "a/go.mod"
    root = tmp_path / "mirror"
    first = {mod: "module a\n", "b/go.mod": "module b\n", x: "package a\n", y: "package b\n"}
    c = _commits(
        root,
        [
            ("seed", first),
            ("b", {mod: "module a\n// b\n", y: "package b\n// b\n"}),
            ("l", {mod: "module a\n// l\n"}),
        ],
    )
    org, ns = unique_org("scip-go-pushed-back"), "code-go-pushed-back"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [x, y], _ago(180))
    for step, (commit, base, path, rows) in enumerate(
        [
            ("seed", "", x, "x"),
            ("seed", "", y, "y"),
            ("b", "seed", x, "x"),
            ("b", "seed", y, "y.b"),
            ("l", "b", x, "x"),
            ("seed", "b", x, "x"),
            ("seed", "b", y, "y"),
        ]
    ):
        listed = [_symbol_file(path, rows)]
        delta = ScipDelta(commit=c[commit], base=c.get(base, ""), files=listed)
        await _stage(repo, org, ns, delta, producer="go")
        await _apply_uploads(org, monkeypatch, _ago(170 - 10 * step))
    assert await repo.get_state(org, ns, "scip_commit_go") == c["seed"]
    assert await repo.scip_stale_marks(org, ns, "go") == {y}


@pytest.mark.asyncio
async def test_a_commit_the_mirror_cannot_tell_counts_as_a_dropped_one(tmp_path: Path) -> None:
    """A commit counts as dropped where neither of the two tips contains it: an abbreviated
    one as the commit it names, and one the mirror holds none under, by either spelling. An
    empty one, of a row older than the column, does not."""
    root = tmp_path / "mirror"
    c = _commits(root, [("seed", {TS: "1"}), ("b", {TS: "2"})])
    _git(root, "checkout", "-q", "-B", "main", c["seed"])
    (root / TS).write_text("3")
    _git(root, "commit", "-qam", "x")
    asked = {c["seed"], c["seed"][:12], c["b"], c["b"][:12], "f" * 12, "f" * 40}
    git_dir, x = str(root / ".git"), _git(root, "rev-parse", "HEAD")
    assert await scip_delta._outside(git_dir, {""}, (x,)) == set()
    assert await scip_delta._outside(git_dir, asked, (x,)) == asked - {c["seed"], c["seed"][:12]}
    assert await scip_delta._outside(git_dir, asked, (x, c["b"])) == {"f" * 12, "f" * 40}


@pytest.mark.asyncio
async def test_the_last_builds_a_batch_reads_are_of_its_own_tier_s_files() -> None:
    """A mark a TypeScript batch gave a Go file no batch of either tier would end. The read
    sees this process's own writes."""
    sequential: list[bool] = []

    async def last(_org: str, _ns: str, paths: list[str]) -> dict[str, LastRow]:
        sequential.append(sequential_reads_active())
        return dict.fromkeys(paths, LastRow("a" * 40, 1, False))

    repo = AsyncMock()
    repo.live_scip_rowed_paths.return_value = {TS, _OTHER, GO, CPP}
    repo.scip_last_rows.side_effect = last
    built = await scip_delta._last_builds(repo, "o", "n", "typescript", {_OTHER})
    assert (built, sequential) == ({TS: "a" * 40}, [True])


@pytest.mark.asyncio
async def test_the_last_build_of_a_file_is_the_one_that_wrote_its_newest_row(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`b` retired the file's one edge and `c` built the file after it: the edge's row still
    names `b`, and the last build is `c`'s. A file only `b` built is `b`'s, and one with no
    compiler row has none."""
    org, ns = unique_org("scip-ts-last-build"), "code-ts-last-build"
    repo = await _repo()
    seed, b, last = "a" * 40, "b" * 40, "c" * 40
    called = _symbol_file(TS, "app.seed")
    called.edges = [ScipEdge(from_qualified_name="app.seed", to_qualified_name="other")]
    for ago, commit, files in (
        (90, seed, [called]),
        (70, b, [_symbol_file(TS, "app.b"), _symbol_file(_OTHER, "other")]),
        (50, last, [_symbol_file(TS, "app.c")]),
    ):
        await _stage_and_apply(
            repo, org, ns, monkeypatch, ScipDelta(commit=commit, files=files), ago
        )
    assert b in (await repo.scip_row_commits(org, ns, [TS]))[TS]
    rows = await repo.scip_last_rows(org, ns, [TS, _OTHER, _THIRD])
    assert {path: row.commit for path, row in rows.items()} == {TS: last, _OTHER: b}


@pytest.mark.asyncio
@pytest.mark.parametrize("spelled", [40, 12], ids=["whole", "abbreviated"])
async def test_a_batch_built_from_the_watermark_s_commit_marks_none_by_either_spelling(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spelled: int
) -> None:
    """A push replaces `a` with `b`, whose batch, built from `a`, applies where no mirror is
    and so keeps the id its upload spells. A second push puts `a` back, built from `b` by its
    full id: that build ran from the watermark's commit and listed what its window moved, so
    `lib/imp.ts`, which `b`'s build wrote, holds at `a` and is not marked."""
    root, other, moved = tmp_path / "mirror", "pkg/b.ts", "lib/imp.ts"
    paths = [TS, other, moved]
    c = _commits(root, [("seed", {p: f"// {p}\n" for p in paths}), ("a", {TS: "// app 2\n"})])
    _git(root, "checkout", "-q", "-b", "other", c["seed"])
    (root / other).write_text("// b 2\n")
    _git(root, "commit", "-qam", "b")
    c["b"] = _git(root, "rev-parse", "HEAD")
    org, ns = unique_org("scip-ts-put-back"), "code-ts-put-back"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180))
    for minutes, name, base, files in (
        (150, "seed", "", paths),
        (120, "a", "seed", [TS]),
        (90, "b", "a", [TS, other, moved]),
        (60, "a", "b", [TS, other]),
    ):
        by_b = name == "b"
        _entry(monkeypatch, org, ns, str(tmp_path / "none.git" if by_b else root / ".git"))
        sha = c[name][:spelled] if by_b else c[name]
        listed = [_symbol_file(p, f"{p}@{name}") for p in files]
        delta = ScipDelta(commit=sha, base=c.get(base, ""), files=listed)
        await _stage_and_apply(repo, org, ns, monkeypatch, delta, minutes)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert await repo.scip_stale_paths(org, ns, paths) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mirror", "then"),
    [
        ("lacks-b", [("d", "a", "lib/c.ts")]),
        ("none", [("e", "d", "lib/d.ts"), ("d", "a", "lib/c.ts")]),
        ("none", [("seed", "pre", "lib/c.ts")]),
    ],
    ids=["base-is-the-watermark", "window-ended-by-its-batch", "build-ran-from-the-batch"],
)
async def test_a_batch_past_a_kept_commit_no_mirror_reads_keeps_its_build_s_files_stale(
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mirror: str,
    then: list[tuple[str, str, str]],
) -> None:
    """A late move took the watermark back to `a` and kept `b`, on a branch of its own,
    whose build wrote `pkg/b.ts`. The batches that follow apply where the mirror lacks `b`,
    or there is none. Whatever the ids alone say of the window, each move drops `b`, so
    `pkg/b.ts`, which none of them lists, reads stale: its rows are of no commit the
    watermark's build saw."""
    root, other = tmp_path / "mirror", "pkg/b.ts"
    paths = [TS, other, "lib/c.ts", "lib/d.ts"]
    c = _commits(
        root,
        [
            ("pre", {p: f"// {p}\n" for p in paths}),
            ("seed", {"lib/c.ts": "// c 2\n"}),
            ("a", {TS: "// app 2\n"}),
        ],
    )
    _git(root, "checkout", "-q", "-b", "replaced")
    (root / other).write_text("// b 2\n")
    _git(root, "commit", "-qam", "b")
    c["b"] = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "-q", "main")
    _git(root, "branch", "-q", "-D", "replaced")  # a clone then holds no `b`
    for name, path in (("d", "lib/c.ts"), ("e", "lib/d.ts")):
        (root / path).write_text(f"// {name}\n")
        _git(root, "commit", "-qam", name)
        c[name] = _git(root, "rev-parse", "HEAD")
    org, ns = unique_org("scip-ts-kept-unread"), "code-ts-kept-unread"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, paths, _ago(300))

    async def upload(minutes: int, commit: str, base: str, *files: str) -> None:
        listed = [_symbol_file(p, f"{p}@{commit}") for p in files]
        delta = ScipDelta(commit=c[commit], base=c.get(base, ""), files=listed)
        await _stage(repo, org, ns, delta, producer="scip-typescript")
        await _apply_uploads(org, monkeypatch, _ago(minutes))

    _entry(monkeypatch, org, ns, str(root / ".git"))
    await upload(270, "pre", "", *paths)
    await upload(240, "b", "a", other)
    await upload(210, "a", "seed", TS)
    entry = await repo.get_state_entry(org, ns, "scip_commit_ts") or {}
    assert (entry["value"], moved_detail_of(entry["detail"])[2]) == (c["a"], c["b"])
    here = _behind(root, c["e"]) if mirror == "lacks-b" else tmp_path / "none.git"
    _entry(monkeypatch, org, ns, str(here))
    for step, (commit, base, path) in enumerate(then):
        await upload(180 - 30 * step, commit, base, path)
    assert await repo.scip_row_commits(org, ns, [other]) == {other: {c["b"]}}
    assert other in await repo.scip_stale_paths(org, ns, paths)


@pytest.mark.asyncio
async def test_a_second_batch_of_a_late_commit_leaves_out_the_files_its_build_wrote(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A late Go batch of `a` moved the watermark back from `b`, kept beside it. The batch
    of `a`'s second module applies where the mirror has neither commit: the first module's
    file holds the rows of its own build and stays unmarked, and `c/z.go`, which only the
    kept commit vouched for, is marked, as this move keeps none."""
    git_dir, c, _blobs = _history(tmp_path, [GO_A, GO_B], changes=("a",))
    org, ns = unique_org("scip-go-late-second"), "code-go-late-second"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [GO_A, GO_B, "c/z.go"], _ago(180))
    behind = str(_behind(Path(git_dir).parent, c["base"]))
    for minutes, mirror, commit, base, files in (
        (150, git_dir, "base", "", (GO_A, GO_B, "c/z.go")),
        (120, git_dir, "b", "a", (GO_B,)),
        (90, git_dir, "a", "base", (GO_A,)),
        (60, behind, "a", "base", (GO_B,)),
    ):
        _entry(monkeypatch, org, ns, mirror)
        delta = ScipDelta(
            commit=c[commit], base=c.get(base, ""), files=[_go_file(p) for p in files]
        )
        await _stage(repo, org, ns, delta, producer="go")
        await _apply_uploads(org, monkeypatch, _ago(minutes))
    assert await repo.get_state(org, ns, "scip_commit_go") == c["a"]
    assert await repo.scip_stale_paths(org, ns, [GO_A, GO_B, "c/z.go"]) == {"c/z.go"}


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [True, False], ids=["read", "unread"])
async def test_a_commit_stored_short_ties_the_rows_of_its_full_id(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, read: bool
) -> None:
    """A batch of `a`, by a 12-character id, applies with no mirror here. The fast tier's
    row of `web/app.ts` is at `a`'s full id, the commit the build compiled, so the file is
    not marked; `web/b.ts`, at `base`, which nothing here ties to `a`, is, by the short id.
    The mirror then fetches `a`, spells the mark's commit out, and the next move ends it, as
    `a` holds the same bytes. Where that read fails, the mark stays and the batch moves."""
    git_dir, c, blobs = _history(tmp_path, [TS, "web/b.ts"], changes=("a",))
    org, ns = unique_org("scip-ts-short-tie"), "code-ts-short-tie"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["a"], blobs["a"])
    _fast_tier_writes(ch_client, org, ns, ["web/b.ts"], _ago(180), c["base"], blobs["base"])
    both = [_symbol_file(TS, "app"), _symbol_file("web/b.ts", "b")]
    _entry(monkeypatch, org, ns, str(tmp_path / "none.git"))
    await _stage(
        repo, org, ns, ScipDelta(commit=c["a"][:12], files=both), producer="scip-typescript"
    )
    await _apply_uploads(org, monkeypatch, _ago(120))
    marks = await repo.scip_revision_marks(org, ns, "typescript")
    assert marks == {"web/b.ts": c["a"][:12]}
    _entry(monkeypatch, org, ns, git_dir)
    commits_here, asked = scip_delta._commits_here, []

    async def of_the_mark(org: str, ns: str, *commits: str) -> Any:
        if commits == (c["a"][:12],):
            asked.append(commits)
            if not read:
                raise gitrepo.GitError("git cat-file rc=128")
        return await commits_here(org, ns, *commits)

    monkeypatch.setattr(scip_delta, "_commits_here", of_the_mark)
    later = ScipDelta(commit=c["b"], base=c["a"], files=both[:1])
    await _stage(repo, org, ns, later, producer="scip-typescript")
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert asked and await repo.get_state(org, ns, "scip_commit_ts") == c["b"]
    assert await repo.scip_stale_paths(org, ns, ["web/b.ts"]) == (set() if read else {"web/b.ts"})


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["missing", "abbreviated", "abbreviated-moved"])
@pytest.mark.parametrize("producer", ["go", "scip-typescript"])
async def test_a_batch_past_a_watermark_that_names_an_abbreviated_commit_applies(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, producer: str, held: str
) -> None:
    """An upload may name its commit by a 12-character id, and its watermark holds that id
    where it applied with no mirror to spell it out. The next batch is of `b` and lists the
    first file. Where the mirror holds one commit under that id, `base`, the batch reads
    the window from it, and marks the second file where that window changed it. Where it
    holds none, as after the branch was rewritten, the window is unknown: the batch marks
    the file it does not list and applies, as a retry of it would find no more."""
    first, second = (GO_A, GO_B) if producer == "go" else (TS, "web/b.ts")
    moved = held == "abbreviated-moved"
    files, changes = ([second, first], ("a",)) if moved else ([first, second], ("b",))
    git_dir, c, _blobs = _history(tmp_path, files, changes=changes)
    org, ns = unique_org("scip-short-mark"), "code-short-mark"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [first, second], _ago(180))
    short = "0123456789ab" if held == "missing" else c["base"][:12]
    seeded = ScipDelta(commit=short, files=[_symbol_file(p, "seed") for p in (first, second)])
    _entry(monkeypatch, org, ns, str(tmp_path / "none.git"))
    await _stage(repo, org, ns, seeded, producer=producer)
    await _apply_uploads(org, monkeypatch, _ago(150))
    key = scip_apply.watermark_key_for(producer)
    assert await repo.get_state(org, ns, key) == short
    _entry(monkeypatch, org, ns, git_dir)
    later = ScipDelta(commit=c["b"], base=c["a"], files=[_symbol_file(first, "b")])
    batch = await _stage(repo, org, ns, later, producer=producer)
    await _apply_uploads(org, monkeypatch, _ago(120))
    assert (await repo.get_scip_batch(org, ns, batch) or {}).get("status") == "applied"
    assert await repo.get_state(org, ns, key) == c["b"]
    marked = await repo.scip_stale_marks(org, ns, scip_apply.tier_for(producer), value=c["b"])
    assert marked == (set() if held == "abbreviated" else {second})
    assert await repo.scip_stale_paths(org, ns, [first, second]) == marked


@pytest.mark.asyncio
async def test_a_batch_that_spells_out_the_watermark_s_abbreviated_commit_is_not_late(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The watermark names `a` by 12 characters, as its batch applied with no mirror here,
    and a batch of `a` names it whole: it is the same commit, which no later one follows, so
    the move keeps none beside it, as a late one would keep `a` as the later commit."""
    git_dir, c, blobs = _history(tmp_path, [TS])
    org, ns = unique_org("scip-ts-short-same"), "code-ts-short-same"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["a"], blobs["a"])
    for mirror, commit, name in (
        (str(tmp_path / "none.git"), c["a"][:12], "one"),
        (git_dir, c["a"], "two"),
    ):
        _entry(monkeypatch, org, ns, mirror)
        delta = ScipDelta(commit=commit, files=[_symbol_file(TS, name)])
        await _stage(repo, org, ns, delta, producer="scip-typescript")
        await _apply_uploads(org, monkeypatch, _ago(120))
    assert await _names(repo, org, ns, TS) == {"two"}
    entry = await repo.get_state_entry(org, ns, "scip_commit_ts") or {}
    assert entry["value"] == c["a"]
    assert moved_detail_of(entry["detail"])[2] == ""
    assert await repo.scip_stale_paths(org, ns, [TS]) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("spelled", [40, 12], ids=["late-whole", "late-abbreviated"])
async def test_a_late_batch_leaves_a_file_a_later_build_of_an_abbreviated_commit_wrote(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spelled: int
) -> None:
    """The build of `b`, uploaded by a 12-character id, applied with no mirror here and
    wrote `web/app.ts`, so its rows and the watermark name `b` so. A late batch of `a`, by
    either spelling of its own commit, leaves the file as `b`'s build wrote it, stale, as
    it does where they name `b` whole, and the watermark holds `a`'s full id."""
    git_dir, c, blobs = _history(tmp_path, [TS])
    org, ns = unique_org("scip-ts-short-later"), "code-ts-short-later"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS], _ago(180), c["b"], blobs["b"])
    for mirror, commit, name in (
        (str(tmp_path / "none.git"), c["b"][:12], "app.b"),
        (git_dir, c["a"][:spelled], "app.a"),
    ):
        _entry(monkeypatch, org, ns, mirror)
        delta = ScipDelta(commit=commit, files=[_symbol_file(TS, name)])
        await _stage(repo, org, ns, delta, producer="scip-typescript")
        await _apply_uploads(org, monkeypatch, _ago(120))
    assert await _names(repo, org, ns, TS) == {"app.b"}
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["a"]
    assert await repo.scip_stale_paths(org, ns, [TS]) == {TS}


@pytest.mark.asyncio
@pytest.mark.parametrize("spelled", [40, 12], ids=["whole", "abbreviated"])
async def test_a_batch_past_a_kept_commit_reads_its_rows_by_either_spelling(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spelled: int
) -> None:
    """`b` changes `web/app.ts` and `c` puts `a`'s bytes back. A batch of `b` that applied
    with no mirror here wrote the file's rows by the spelling it gave `b`, and a second,
    which lists only `pkg/b.ts`, moved the watermark to `b`'s full id. A late batch of `a`
    keeps that beside `a`. The next batch, of `d` from `c`, does not list `web/app.ts`: its
    rows are of `b`, whose bytes `c` replaced, so they read stale, though `a` and `c` hold
    the file alike."""
    root, other = tmp_path / "mirror", "pkg/b.ts"
    c = _commits(
        root,
        [
            ("a", {TS: "// app\n", other: "// b\n"}),
            ("b", {TS: "// app 2\n", other: "// b 2\n"}),
            ("c", {TS: "// app\n"}),
            ("d", {other: "// b 3\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-short-kept"), "code-ts-short-kept"
    repo = await _repo()

    async def upload(minutes: int, commit: str, base: str, *files: ScipFile, mirror: Path) -> None:
        _entry(monkeypatch, org, ns, str(mirror))
        delta = ScipDelta(commit=commit, base=base, files=list(files))
        await _stage(repo, org, ns, delta, producer="scip-typescript")
        await _apply_uploads(org, monkeypatch, _ago(minutes))

    held, none = root / ".git", tmp_path / "none.git"
    _fast_tier_writes(ch_client, org, ns, [TS, other], _ago(180))
    both = (_symbol_file(TS, "app.b"), _symbol_file(other, "b.b"))
    await upload(150, c["b"][:spelled], "", *both, mirror=none)
    await upload(140, c["b"], c["a"], both[1], mirror=held)
    await upload(130, c["a"], "", _symbol_file(other, "b.a"), mirror=held)
    entry = await repo.get_state_entry(org, ns, "scip_commit_ts") or {}
    assert moved_detail_of(entry["detail"])[2] == c["b"]
    assert await repo.scip_row_commits(org, ns, [TS]) == {TS: {c["b"][:spelled]}}
    await upload(60, c["d"], c["c"], _symbol_file(other, "b.d"), mirror=held)
    assert await repo.get_state(org, ns, "scip_commit_ts") == c["d"]
    assert await _names(repo, org, ns, TS) == {"app.b"}
    assert await repo.scip_stale_paths(org, ns, [TS, other]) == {TS}


@pytest.mark.asyncio
@pytest.mark.parametrize("spelled", [40, 12], ids=["whole", "abbreviated"])
async def test_a_late_batch_names_its_window_by_the_later_commit_s_full_id(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spelled: int
) -> None:
    """The build of `b`, which changed a config, applied with no mirror here, so the
    watermark names `b` as its upload did. A late batch of `a` writes `lib/c.ts`, which
    `b`'s build did not list, and marks it with the window from `a` to `b` by both full
    ids, the name the batch of that window ends it by."""
    root, other, third = tmp_path / "mirror", "pkg/b.ts", "lib/c.ts"
    config = "web/tsconfig.json"
    c = _commits(
        root,
        [
            ("a", {other: "// b\n", third: "// c\n", config: "{}\n"}),
            ("b", {other: "// b 2\n", config: '{"compilerOptions": {}}\n'}),
        ],
    )
    org, ns = unique_org("scip-ts-short-late"), "code-ts-short-late"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [other, third], _ago(180))
    for mirror, commit, path in (
        (tmp_path / "none.git", c["b"][:spelled], other),
        (root / ".git", c["a"], third),
    ):
        _entry(monkeypatch, org, ns, str(mirror))
        delta = ScipDelta(commit=commit, files=[_symbol_file(path, path)])
        await _stage(repo, org, ns, delta, producer="scip-typescript")
        await _apply_uploads(org, monkeypatch, _ago(120))
    window = f"window:{c['a']}..{c['b']}"
    assert await repo.scip_stale_marks(org, ns, "typescript", value=window) == {third}


@pytest.mark.asyncio
@pytest.mark.parametrize("spelled", [40, 12], ids=["whole", "abbreviated"])
async def test_the_batch_of_a_window_ends_its_marks_by_either_spelling(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spelled: int
) -> None:
    """A producer names its commits by 40 or by 12 characters. The batch of `b` applies
    past the window `base..a`, which changed a config, and marks the files it does not
    list. The batch of `a`, built over that window, ends the mark of `lib/c.ts`, which it
    does not name."""
    root, other, third = tmp_path / "mirror", "pkg/b.ts", "lib/c.ts"
    config = "web/tsconfig.json"
    c = _commits(
        root,
        [
            ("base", {TS: "// app\n", other: "// b\n", third: "// c\n", config: "{}\n"}),
            ("a", {config: '{"compilerOptions": {}}\n'}),
            ("b", {other: "// b 2\n"}),
        ],
    )
    org, ns = unique_org("scip-ts-short-window"), "code-ts-short-window"
    _entry(monkeypatch, org, ns, str(root / ".git"))
    repo = await _repo()
    paths = [TS, other, third]
    _fast_tier_writes(ch_client, org, ns, paths, _ago(180))
    stale = []
    for minutes, commit, base, files in (
        (150, "base", "", paths),
        (120, "b", "a", [other]),
        (90, "a", "base", [TS]),
    ):
        listed = [_symbol_file(p, f"{p}@{commit}") for p in files]
        ids = {"commit": c[commit][:spelled], "base": c.get(base, "")[:spelled]}
        await _stage(repo, org, ns, ScipDelta(files=listed, **ids), producer="scip-typescript")
        await _apply_uploads(org, monkeypatch, _ago(minutes))
        stale.append(await repo.scip_stale_paths(org, ns, paths) - {other})
    assert stale == [set(), {TS, third}, set()]


@pytest.mark.asyncio
async def test_a_batch_that_names_itself_again_after_another_keeps_its_files_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch applies `web/app.ts` and its move is held. Another batch, first in the poll
    as its upload began earlier, marks `web/app.ts` stale before it takes the tier's
    `applying_key`, and moves. The held one then names itself again, past the clock margin,
    and is cut before its first row: its first attempt's rows precede the key's version
    that names it now, and `web/app.ts` reads stale by that mark until the batch moves."""
    org, ns = unique_org("scip-ts-renamed"), "code-ts-renamed"
    other = "web/b.ts"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, other], _ago(180))
    seeded = ScipDelta(commit=C1, files=[_symbol_file(TS, "app"), _symbol_file(other, "b")])

    @contextlib.contextmanager
    def written(minutes: int) -> Iterator[None]:  # rows as old as the pass that wrote them
        at = int(_ago(minutes).replace(tzinfo=UTC).timestamp()) * 1_000_000_000
        with monkeypatch.context() as clock:
            clock.setattr(rows_module, "version_now", lambda: at)
            yield

    async def upload(delta: ScipDelta, minutes: int) -> None:
        batch = await _stage(repo, org, ns, delta, producer="scip-typescript")
        record = {"commit_sha": delta.commit, "total_parts": 1, "producer": "scip-typescript"}
        await repo.upsert_scip_batch(org, ns, batch, created_at=_ago(minutes), **record)

    with written(150):
        await _stage_and_apply(repo, org, ns, monkeypatch, seeded, 150)
    await upload(ScipDelta(commit=C2, files=[_symbol_file(TS, "app.2")]), 123)
    with written(120), monkeypatch.context() as patch:
        patch.setattr(scip_apply, "_publish", AsyncMock(return_value=False))
        await _apply_uploads(org, monkeypatch, _ago(120))
    assert await _names(repo, org, ns, TS) == {"app.2"}
    first = await repo.get_state_entry(org, ns, "scip_commit_ts_applying") or {}

    apply_whole = scip_delta.apply_delta

    async def cut(repo: Any, org: str, ns: str, delta: Any, **kw: Any) -> Any:
        if delta.commit == C2:
            raise entry_lock.EntryLockLost("cut before its first row")
        return await apply_whole(repo, org, ns, delta, **kw)

    await upload(ScipDelta(commit=C3, files=[_symbol_file(other, "b.3")]), 125)
    with written(90), monkeypatch.context() as patch:
        patch.setattr(scip_delta, "apply_delta", cut)
        await _apply_uploads(org, monkeypatch, _ago(90))
    assert await repo.get_state(org, ns, "scip_commit_ts") == C3
    again = await repo.get_state_entry(org, ns, "scip_commit_ts_applying") or {}
    assert again["value"] == first["value"] and again["version"] > first["version"]
    assert await repo.scip_stale_paths(org, ns, [TS, other]) == {TS}
    assert await repo.scip_stale_marks(org, ns, "typescript", value=C2) == {TS}
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, "scip_commit_ts") == C2
    assert await repo.scip_stale_paths(org, ns, [TS]) == set()


@pytest.mark.asyncio
async def test_an_apply_whose_move_did_not_follow_leaves_every_file_it_listed_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch's first attempt lists `web/app.ts`, whose rows it finds unchanged, and its
    move is held. The file holds a row of the attempt's commit, written again
    (`_apply_file`), so the attempt of other parts under the same ID that moves the
    watermark marks it stale, as it marks every file the first may have written."""
    org, ns = unique_org("scip-ts-unmoved-same"), "code-ts-unmoved-same"
    other = "web/b.ts"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [TS, other], _ago(180))
    await _stage(
        repo,
        org,
        ns,
        ScipDelta(commit=C1, files=[_symbol_file(TS, "app")]),
        producer="scip-typescript",
    )
    with monkeypatch.context() as clock:  # `C1`'s rows as old as its move, past the margin
        at = int(_ago(150).replace(tzinfo=UTC).timestamp()) * 1_000_000_000
        clock.setattr(rows_module, "version_now", lambda: at)
        await _apply_uploads(org, monkeypatch, _ago(150))
    first = ScipDelta(commit=C2, files=[_symbol_file(TS, "app")])
    batch = await _stage(repo, org, ns, first, producer="scip-typescript")

    async def held(*_args: Any, **_kw: Any) -> bool:
        return False

    with monkeypatch.context() as patch:
        patch.setattr(scip_apply, "_publish", held)
        await _apply_uploads(org, monkeypatch, _ago(120))
    assert await repo.get_state(org, ns, "scip_commit_ts") == C1
    second = ScipDelta(commit=C2, files=[_symbol_file(other, "b")])
    await _stage(repo, org, ns, second, producer="scip-typescript", batch=batch)
    await _apply_uploads(org, monkeypatch, _ago(60))
    assert await repo.get_state(org, ns, "scip_commit_ts") == C2
    assert await repo.scip_stale_paths(org, ns, [TS, other]) == {TS}
