"""A compiler tier follows the branch head in the entry's mirror, not the
parser tier's `git_head` watermark: a parser backlog does not hold the
compiled index back. Before the first index it waits; a mirror that cannot
answer falls back to `git_head`."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock

import pytest

from server.code.app.index.compiler_tier import compiler_target
from server.code.workers import scip_py_delta as py_w
from tests.unit.code_fixtures import repo_config


def _mirror(tmp_path: Path) -> tuple[Path, str, str]:
    """A bare mirror whose `main` is two commits ahead of the first one."""
    work = tmp_path / "work"
    run = lambda *a, cwd=work: subprocess.run(  # noqa: E731
        ["git", *a], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()
    work.mkdir()
    run("init", "-q", "-b", "main")
    run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "one")
    first = run("rev-parse", "HEAD")
    for m in ("two", "three"):
        run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", m)
    head = run("rev-parse", "HEAD")
    bare = tmp_path / "mirror.git"
    run("clone", "-q", "--bare", str(work), str(bare), cwd=tmp_path)
    return bare, first, head


def _repo(git_head: str, **state: str) -> AsyncMock:
    repo = AsyncMock()

    async def get_state(org, ns, key):
        return {"git_head": git_head, **state}.get(key, "")

    async def get_state_entry(org, ns, key):
        value = await get_state(org, ns, key)
        return {"value": value, "detail": ""} if value else None

    repo.get_state.side_effect = get_state
    repo.get_state_entry.side_effect = get_state_entry
    repo.live_scip_paths.return_value = set()
    return repo


def _Cfg(git_dir: str) -> Any:
    return repo_config(
        org="org", namespace="code-py", scip_producer="python", git_branch="main", git_dir=git_dir
    )


@pytest.mark.asyncio
async def test_target_is_the_mirror_head_when_the_parser_tier_lags(tmp_path: Path) -> None:
    bare, first, head = _mirror(tmp_path)
    assert await compiler_target(_repo(first), _Cfg(str(bare))) == head


@pytest.mark.asyncio
async def test_no_first_index_means_no_target(tmp_path: Path) -> None:
    bare, _, _ = _mirror(tmp_path)
    assert await compiler_target(_repo(""), _Cfg(str(bare))) == ""


@pytest.mark.asyncio
async def test_an_unreadable_mirror_falls_back_to_git_head(tmp_path: Path) -> None:
    assert await compiler_target(_repo("a" * 40), _Cfg(str(tmp_path / "missing.git"))) == "a" * 40


@pytest.mark.asyncio
async def test_the_python_worker_indexes_the_mirror_head(monkeypatch, tmp_path: Path) -> None:
    bare, first, head = _mirror(tmp_path)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setattr(py_w.settings, "code_scip_checkout_dir", str(checkout))
    monkeypatch.setattr(py_w.settings, "code_scip_python_path", sys.executable)
    windows: list[tuple[str, str]] = []

    async def fake_git(cwd, *args, **kw):
        return None

    async def fake_harness(co, base, target, delta_path, **_):
        windows.append((base, target))  # no delta file: no Python changes

    monkeypatch.setattr(py_w, "git", fake_git)
    monkeypatch.setattr(py_w, "_run_harness", fake_harness)
    repo = _repo(first, scip_commit_py=first)
    result = py_w.CodeScipPyDeltaResult()
    await py_w._run_repo(repo, _Cfg(str(bare)), result)
    assert windows == [(first, head)]
    repo.set_state.assert_awaited_with("org", "code-py", py_w.WATERMARK, head, updated_at=ANY)


_STAMP = datetime(2026, 1, 1, 12, 0, 0)  # the pass's own stamp, which restamp_current writes


_BATCH = {"detail": "batch-1"}  # a batch's watermark: its detail names the batch
_MOVED = {"value": "u" * 40}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("newer", "other", "entry", "in_fence", "producer", "outcome"),
    [
        (True, False, {}, {}, "go", "written"),
        (False, False, {}, {}, "go", "read"),  # nothing reads stale by age
        (True, True, {}, {}, "go", "read"),  # a newer row holds another commit
        (True, False, {"updated_at": _STAMP}, {}, "go", "read"),  # the stamp would not move
        (True, False, _MOVED, {}, "go", "read"),  # it moved on before the pass read it
        (True, False, None, {}, "go", "read"),  # it was cleared since
        (True, False, _BATCH, _BATCH, "go", "read"),  # a Go batch vouches for its modules only
        (True, False, {}, _MOVED, "go", "fenced"),  # a batch moved it since the reads
        (True, False, {}, _BATCH, "typescript", "fenced"),  # a batch at the target since
        (True, False, _BATCH, _BATCH, "typescript", "written"),  # a batch's, its id kept
    ],
    ids=[
        "target-rows",
        "nothing-stale",
        "another-commit",
        "not-forward",
        "moved",
        "gone",
        "go-batch",
        "moved-before-the-write",
        "a-batch-before-the-write",
        "batch",
    ],
)
async def test_a_current_pass_restamps_only_rows_its_target_holds(
    monkeypatch: pytest.MonkeyPatch,
    newer: bool,
    other: bool,
    entry: dict[str, Any] | None,
    in_fence: dict[str, Any],
    producer: str,
    outcome: str,
) -> None:
    """A row written before the pass's stamp and indexed at the target holds what the
    build compiled. A newer row indexed at another commit, which a fast tier on another
    host may write from a mirror ahead of this one, keeps the stamp where it is, and so
    does a watermark that moved since the pass read it, or that a Go batch wrote. The
    reads take no fence. A write that is due takes the namespace's file-rows fence, where
    every batch writes its watermark, reads the entry again there, and writes only over
    the one it read, keeping its detail."""
    from server.code.app.index import compiler_tier
    from server.code.domain.index.compiler_tiers import SUFFIXES
    from server.code.store.index import base as store_base
    from server.core.ch import sequential_reads_active

    target, key = "t" * 40, f"scip_commit_{producer}"
    repo = _repo(target)
    written = {"value": target, "detail": "", "updated_at": _STAMP - timedelta(minutes=10)}
    fences: list[list[tuple[str, str]]] = []
    fenced = False

    @asynccontextmanager
    async def fence(namespaces: list[tuple[str, str]], **_: Any) -> AsyncIterator[Any]:
        nonlocal fenced
        fences.append(namespaces)
        fenced = True
        try:
            yield lambda _uncertain: None
        finally:
            fenced = False

    async def state_entry(*a: Any) -> dict[str, Any] | None:
        assert a == ("org", "code", key)
        assert sequential_reads_active()  # a move on another host is seen
        if entry is None:
            return None
        return {**written, **entry, **(in_fence if fenced else {})}

    async def written_after(*a: Any, limit: int, other_than: str = "") -> list[str]:
        assert a == ("org", "code", key, SUFFIXES[producer]) and limit == 1
        assert other_than in ("", target)
        assert sequential_reads_active() and not fenced  # a row another host inserted is seen
        return ["a/x"] if newer and (other or not other_than) else []

    async def set_state(*a: Any, **kw: Any) -> None:
        assert fenced

    monkeypatch.setattr(store_base, "file_rows_fence", fence)
    repo.get_state_entry.side_effect = state_entry
    repo.paths_written_after.side_effect = written_after
    repo.set_state.side_effect = set_state
    cfg = repo_config(org="org", namespace="code")
    await compiler_tier.restamp_current(repo, cfg, producer, key, target, _STAMP)
    assert fences == ([] if outcome == "read" else [[("org", "code")]])
    if outcome == "written":
        repo.set_state.assert_awaited_once_with(
            "org", "code", key, target, (entry or {}).get("detail", ""), updated_at=_STAMP
        )
    else:
        repo.set_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_restamp_that_finds_the_fence_held_is_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """A held file-rows fence holds a restamp that is due, unwritten (`FileRowsHeld`): the
    pass skips the entry and the next one restamps it."""
    from server.code.app.index import compiler_tier
    from server.code.store.index import base as store_base
    from server.core.lease_writes import FenceUnavailableError

    @asynccontextmanager
    async def held(*_: Any, **__: Any) -> AsyncIterator[Any]:
        raise FenceUnavailableError("busy", kind="admission_deadline")
        yield

    monkeypatch.setattr(store_base, "file_rows_fence", held)
    target = "t" * 40
    repo = _repo(target)
    repo.get_state_entry.side_effect = None
    repo.get_state_entry.return_value = {
        "value": target,
        "detail": "",
        "updated_at": _STAMP - timedelta(minutes=10),
    }
    repo.paths_written_after.side_effect = lambda *a, other_than="", **kw: (
        [] if other_than else ["a/x.go"]
    )
    cfg = repo_config(org="org", namespace="code-go")
    with pytest.raises(store_base.FileRowsHeld, match="the file-rows fence of org/code-go"):
        await compiler_tier.restamp_current(repo, cfg, "go", "scip_commit_go", target, _STAMP)
    repo.get_state_entry.assert_awaited_once()  # the read outside the fence
    repo.set_state.assert_not_awaited()


def test_the_stamp_is_the_margin_before_this_second(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index import compiler_tier

    now = datetime(2026, 12, 1, 12, 0, 0)
    monkeypatch.setattr(compiler_tier, "naive_utc_now_seconds", lambda: now)
    assert compiler_tier.target_stamp() == now - compiler_tier.CLOCK_MARGIN


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("worker", "result"),
    [("scip_ts_delta", "CodeScipTsDeltaResult"), ("scip_go_delta", "CodeScipGoDeltaResult")],
)
@pytest.mark.parametrize("held", [False, True], ids=["settled", "fence-held"])
async def test_a_native_pass_stamps_its_watermark_before_it_reads_its_target(
    monkeypatch: pytest.MonkeyPatch, worker: str, result: str, held: bool
) -> None:
    """A file row the fast tier writes while the build runs is newer than the watermark,
    so it reads stale against the build instead of current with its edges; a pass that
    finds the tier current re-stamps it (`restamp_current`). Between the stamp and the
    target it takes and gives up the file-rows fence, so every row stamped before the
    stamp is there for those reads; a held fence holds the pass before it reads
    anything (`FileRowsHeld`)."""
    import importlib
    from contextlib import asynccontextmanager

    from server.code.store.index import base as store_base
    from server.core.lease_writes import FenceUnavailableError

    w = importlib.import_module(f"server.code.workers.{worker}")
    steps: list[str] = []

    @asynccontextmanager
    async def fence(namespaces: list[tuple[str, str]], **kw: Any) -> Any:
        if held:
            raise FenceUnavailableError("a previous leased write is still settling", kind="busy")
        steps.append(f"fence {namespaces}")
        yield lambda _: None

    monkeypatch.setattr(store_base, "file_rows_fence", fence)

    def stamp() -> datetime:
        steps.append("stamp")
        return _STAMP

    async def target(repo: Any, cfg: Any) -> str:
        steps.append("target")
        return "c" * 40

    async def restamp(
        repo: Any, cfg: Any, producer: str, key: str, at: str, stamp: datetime
    ) -> None:
        steps.append(f"restamp {producer} {key} {at[:1]} {stamp}")

    monkeypatch.setattr(w, "target_stamp", stamp)
    monkeypatch.setattr(w, "compiler_target", target)
    monkeypatch.setattr(w, "restamp_current", restamp)
    if worker == "scip_go_delta":
        monkeypatch.setattr(w, "_unnamed_module_failure", AsyncMock(return_value=False))
        monkeypatch.setattr(w, "_kept_when_nothing_built", AsyncMock(return_value=False))
    repo = _repo("c" * 40, **{w.WATERMARK: "c" * 40})
    cfg = repo_config(org="org", namespace="n")
    if held:
        with pytest.raises(store_base.FileRowsHeld, match="the file-rows fence of org/n"):
            await w._run_repo(repo, cfg, getattr(w, result)())
        assert steps == ["stamp"]
        return
    await w._run_repo(repo, cfg, getattr(w, result)())
    assert steps == [
        "stamp",
        "fence [('org', 'n')]",
        "target",
        f"restamp {w.PRODUCER} {w.WATERMARK} c {_STAMP}",
    ]
