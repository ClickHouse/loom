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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("newer", "other", "entry", "native", "restamped"),
    [
        (True, False, {}, True, True),
        (False, False, {}, False, False),  # nothing reads stale by age: no write
        (True, True, {}, False, False),  # a newer row holds another commit
        (True, False, {"updated_at": _STAMP}, False, False),  # the stamp would not move forward
        (True, False, {"value": "u" * 40}, False, False),  # it moved on since the pass read it
        (True, False, None, False, False),  # it was cleared since
        (True, False, {"detail": "batch-1"}, False, True),  # a batch's, its id kept
        (True, False, {"detail": "batch-1"}, True, False),  # a batch's, for a native pass only
    ],
    ids=[
        "target-rows",
        "nothing-stale",
        "another-commit",
        "not-forward",
        "moved",
        "gone",
        "batch",
        "batch-native",
    ],
)
async def test_a_current_pass_restamps_only_rows_its_target_holds(
    monkeypatch: pytest.MonkeyPatch,
    newer: bool,
    other: bool,
    entry: dict[str, Any] | None,
    native: bool,
    restamped: bool,
) -> None:
    """A row written before the pass's stamp and indexed at the target holds what the
    build compiled. A newer row indexed at another commit, which a fast tier on another
    host may write from a mirror ahead of this one, keeps the stamp where it is, and so
    does a watermark that moved since the pass read it, and, for a native pass, one a batch
    wrote. The reads and the write are in the namespace's file-rows fence, where a batch
    writes the watermark too, and the write keeps the entry's detail."""
    from server.code.app.index import compiler_tier
    from server.code.store.index import base as store_base
    from server.core.ch import sequential_reads_active

    target = "t" * 40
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
        assert sequential_reads_active() and fenced  # a move on another host is seen
        return None if entry is None else {**written, **entry}

    async def written_after(*a: Any, limit: int, other_than: str = "") -> list[str]:
        assert a == ("org", "code-go", "scip_commit_go", (".go",)) and limit == 1
        assert other_than in ("", target)
        assert sequential_reads_active() and fenced  # a row another host inserted is seen
        return ["a/x.go"] if newer and (other or not other_than) else []

    async def set_state(*a: Any, **kw: Any) -> None:
        assert fenced

    monkeypatch.setattr(store_base, "file_rows_fence", fence)
    repo.get_state_entry.side_effect = state_entry
    repo.paths_written_after.side_effect = written_after
    repo.set_state.side_effect = set_state
    cfg = repo_config(org="org", namespace="code-go")
    await compiler_tier.restamp_current(
        repo, cfg, "go", "scip_commit_go", target, _STAMP, native=native
    )
    assert fences == [[("org", "code-go")]]
    repo.get_state_entry.assert_awaited_once_with("org", "code-go", "scip_commit_go")
    if restamped:
        detail = (entry or {}).get("detail", "")
        repo.set_state.assert_awaited_once_with(
            "org", "code-go", "scip_commit_go", target, detail, updated_at=_STAMP
        )
    else:
        repo.set_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_restamp_that_finds_the_fence_held_is_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """A held file-rows fence holds the restamp, unwritten (`FileRowsHeld`): the pass
    skips the entry and the next one restamps it."""
    from server.code.app.index import compiler_tier
    from server.code.store.index import base as store_base
    from server.core.lease_writes import FenceUnavailableError

    @asynccontextmanager
    async def held(*_: Any, **__: Any) -> AsyncIterator[Any]:
        raise FenceUnavailableError("busy", kind="admission_deadline")
        yield

    monkeypatch.setattr(store_base, "file_rows_fence", held)
    repo = _repo("t" * 40)
    cfg = repo_config(org="org", namespace="code-go")
    with pytest.raises(store_base.FileRowsHeld):
        await compiler_tier.restamp_current(repo, cfg, "go", "scip_commit_go", "t" * 40, _STAMP)
    repo.get_state_entry.assert_not_awaited()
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
        repo: Any, cfg: Any, producer: str, key: str, at: str, stamp: datetime, native: bool = False
    ) -> None:
        steps.append(f"restamp {producer} {key} {at[:1]} {stamp} native={native}")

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
        # the Go pass restamps only a watermark no batch wrote
        f"restamp {w.PRODUCER} {w.WATERMARK} c {_STAMP} native={w.PRODUCER == 'go'}",
    ]
