"""A file's compiler-tier rows are as current as the last run of the tier that owns its
suffix (`compiler_tiers.SUFFIXES`): a TypeScript, Go or Python file is never read fresh
or stale against the C++ tier's run, and a Go file whose module that run did not build
is not read fresh either."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index.compiler_tier import TierDegraded
from server.code.app.index.output_mask import Unmasked
from server.code.app.index.scip_delta import ScipDelta, ScipFile, ScipSymbol, apply_delta
from server.code.store.index import CodeRepo
from server.code.store.index import base as store_base
from server.code.workers import scip_go_delta as go_worker
from server.core.ch import get_client
from tests.integration._resources import unique_org
from tests.unit.code_fixtures import repo_config

TS, GO, STUB, PY, CPP = "web/app.ts", "cmd/main.go", "lib/api.pyi", "lib/run.py", "src/core.cpp"


def _go_file(path: str) -> ScipFile:
    return ScipFile(path=path, symbols=[ScipSymbol(qualified_name=path, line_start=1, line_end=2)])


def _ago(minutes: int) -> datetime:
    """Naive UTC, as the store's clock (`_now`) hands it out."""
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=minutes)


def _fast_tier_writes(ch_client: Any, org: str, ns: str, paths: list[str], at: datetime) -> None:
    """The fast tier's row of each file, written when its bytes changed at `at`. The raw
    client reads a naive datetime as the host's local time, so it gets `at` marked UTC."""
    ch_client.insert(
        "loom.code_files",
        [[org, ns, p, at.replace(tzinfo=UTC)] for p in paths],
        column_names=["org", "namespace", "path", "created_at"],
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
    """Each tier of `keys` writes its watermark at `at`; `commit=''` is a full-run reset."""
    with monkeypatch.context() as clock:
        clock.setattr(store_base, "_now", lambda: at)
        for key in keys:
            await repo.set_state(org, ns, key, commit)


async def _repo() -> CodeRepo:
    await get_client().connect()
    return CodeRepo()


@pytest.mark.asyncio
async def test_each_file_reads_against_the_watermark_of_the_tier_that_owns_it(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("scip-tier-watermark"), "code-tier-watermark"
    paths = [TS, GO, STUB, CPP]
    repo = await _repo()

    _fast_tier_writes(ch_client, org, ns, paths, _ago(180))
    await _tiers_ran(
        repo,
        org,
        ns,
        _ago(120),
        ["scip_commit_ts", "scip_commit_go", "scip_commit_py"],
        monkeypatch,
    )
    # no C++ run in the namespace: only the C++ file has no watermark to be current against
    assert await repo.scip_stale_paths(org, ns, paths) == {CPP}

    _fast_tier_writes(ch_client, org, ns, paths, _ago(60))
    assert await repo.scip_stale_paths(org, ns, paths) == set(paths)

    await _tiers_ran(repo, org, ns, _ago(15), ["scip_commit_ts", "scip_commit_go"], monkeypatch)
    assert await repo.scip_stale_paths(org, ns, paths) == {STUB, CPP}

    # a reset for a full run clears the watermark: the tier's rows are not current again
    # until that run lands
    await _tiers_ran(repo, org, ns, _ago(10), ["scip_commit_go"], monkeypatch, commit="")
    assert await repo.scip_stale_paths(org, ns, paths) == {GO, STUB, CPP}


@pytest.mark.asyncio
async def test_a_cpp_run_vouches_for_no_other_tiers_file(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("scip-tier-watermark"), "code-tier-watermark"
    paths = [TS, GO, STUB, PY, CPP]
    repo = await _repo()

    _fast_tier_writes(ch_client, org, ns, paths, _ago(60))
    await _tiers_ran(repo, org, ns, _ago(30), ["scip_commit"], monkeypatch)
    # a Python file reads stale too while the Python tier has not run
    assert await repo.scip_stale_paths(org, ns, paths) == {TS, GO, STUB, PY}


@pytest.mark.asyncio
async def test_a_go_module_a_pass_did_not_build_reads_stale_until_its_delta_applies(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A namespace that runs only Go: the branch changes a file in module `a` and one in
    module `b`; `a` fails to build and `b` builds. The watermark moves past both changes
    while `a`'s rows still describe its last build, so its file reads stale until a pass
    builds `a` and applies it."""
    org, ns = unique_org("scip-go-partial"), "code-go-partial"
    a, b = "a/x.go", "b/y.go"
    repo = await _repo()
    _fast_tier_writes(ch_client, org, ns, [a, b], _ago(180))
    first = ScipDelta(commit="1" * 40, files=[_go_file(a), _go_file(b)])
    await apply_delta(repo, org, ns, first, tier="go")
    await _tiers_ran(repo, org, ns, _ago(120), ["scip_commit_go"], monkeypatch, commit="1" * 40)
    _fast_tier_writes(ch_client, org, ns, [a, b], _ago(60))
    await repo.set_state(org, ns, "git_head", "2" * 40)
    builds = {"a": False, "b": True}

    async def harness(co: Path, base: str, head: str, out: Path, modules: list[str], cfg: Any):
        log = ""
        for m in modules:
            if not builds[m]:
                log += f"skip {m}: scip-go failed: x\n"
                continue
            files = [_go_file(p).model_dump() for p in (a, b) if p.startswith(f"{m}/")]
            delta = {"delta_version": 1, "commit": head, "files": files}
            (out / f"{m}.json").write_text(json.dumps(delta))
            log += f"done {m}\n"
        return Unmasked(log.encode())

    monkeypatch.setattr(go_worker, "_resolve_paths", lambda cfg: (tmp_path, tmp_path, None))
    monkeypatch.setattr(go_worker, "git", AsyncMock())
    monkeypatch.setattr(go_worker, "_run_harness", harness)
    monkeypatch.setattr(go_worker, "_module_dirs", AsyncMock(return_value=["a", "b"]))
    monkeypatch.setattr(go_worker, "_changed_paths", AsyncMock(return_value=[a, b]))
    cfg = repo_config(org=org, namespace=ns, scip_producer="go")
    result = go_worker.CodeScipGoDeltaResult()
    with pytest.raises(TierDegraded):
        await go_worker._run_repo(repo, cfg, result)
    assert await repo.get_state(org, ns, "scip_commit_go") == "2" * 40
    assert await repo.scip_stale_paths(org, ns, [a, b]) == {a}

    builds["a"] = True  # the next pass runs `a` again from the base it failed at
    assert await go_worker._run_repo(repo, cfg, result)
    assert await repo.scip_stale_paths(org, ns, [a, b]) == set()
    assert await repo.scip_stale_marks(org, ns, "go") == set()
