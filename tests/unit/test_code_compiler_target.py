"""A compiler tier follows the branch head in the entry's mirror, not the
parser tier's `git_head` watermark: a parser backlog does not hold the
compiled index back. Before the first index it waits; a mirror that cannot
answer falls back to `git_head`."""

from __future__ import annotations

import subprocess
import sys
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
    ("newer", "other", "entry", "restamped"),
    [
        (True, False, {}, True),
        (False, False, {}, False),  # nothing reads stale by age: no write
        (True, True, {}, False),  # a newer row holds another commit
        (True, False, {"updated_at": _STAMP}, False),  # the stamp would not move forward
        (True, False, {"value": "u" * 40}, False),  # it moved on since the pass read it
        (True, False, None, False),  # it was cleared since
    ],
    ids=[
        "target-rows",
        "nothing-stale",
        "another-commit",
        "not-forward",
        "moved",
        "gone",
    ],
)
async def test_a_current_pass_restamps_only_rows_its_target_holds(
    newer: bool, other: bool, entry: dict[str, Any] | None, restamped: bool
) -> None:
    """A row written before the pass's stamp and indexed at the target holds what the
    build compiled. A newer row indexed at another commit, which a fast tier on another
    host may write from a mirror ahead of this one, keeps the stamp where it is, and so
    does a watermark that moved since the pass read it."""
    from server.code.app.index import compiler_tier

    target = "t" * 40
    repo = _repo(target)
    written = {"value": target, "detail": "", "updated_at": _STAMP - timedelta(minutes=10)}
    repo.get_state_entry.side_effect = None
    repo.get_state_entry.return_value = None if entry is None else {**written, **entry}

    async def written_after(*a: Any, limit: int, other_than: str = "") -> list[str]:
        assert a == ("org", "code-go", "scip_commit_go", (".go",)) and limit == 1
        assert other_than in ("", target)
        return ["a/x.go"] if newer and (other or not other_than) else []

    repo.paths_written_after.side_effect = written_after
    cfg = repo_config(org="org", namespace="code-go")
    await compiler_tier.restamp_current(repo, cfg, "go", "scip_commit_go", target, _STAMP)
    repo.get_state_entry.assert_awaited_once_with("org", "code-go", "scip_commit_go")
    if restamped:
        repo.set_state.assert_awaited_once_with(
            "org", "code-go", "scip_commit_go", target, updated_at=_STAMP
        )
    else:
        repo.set_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_current_pass_takes_the_file_rows_fence_before_it_reads_the_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every file row stamped before the pass's stamp has landed when it reads which rows
    are newer than the watermark (`settle_file_rows`), so one indexed at another commit
    is there to keep the stamp where it is."""
    from contextlib import asynccontextmanager

    from server.code.app.index import compiler_tier
    from server.code.store.index import base as store_base

    target, steps = "t" * 40, []
    repo = _repo(target)
    repo.get_state_entry.side_effect = None
    repo.get_state_entry.return_value = {
        "value": target,
        "detail": "",
        "updated_at": _STAMP - timedelta(minutes=10),
    }

    @asynccontextmanager
    async def fence(namespaces: list[tuple[str, str]], **kw: Any) -> Any:
        steps.append(f"fence {namespaces}")
        yield lambda _: None

    async def written_after(*a: Any, limit: int, other_than: str = "") -> list[str]:
        steps.append(f"read {other_than[:1]}")
        return ["a/x.go"]

    monkeypatch.setattr(store_base, "file_rows_fence", fence)
    repo.paths_written_after.side_effect = written_after
    cfg = repo_config(org="org", namespace="code-go")
    await compiler_tier.restamp_current(repo, cfg, "go", "scip_commit_go", target, _STAMP)
    assert steps == ["fence [('org', 'code-go')]", "read ", "read t"]
    repo.set_state.assert_not_awaited()  # a newer row of another commit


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
async def test_a_native_pass_stamps_its_watermark_before_it_reads_its_target(
    monkeypatch: pytest.MonkeyPatch, worker: str, result: str
) -> None:
    """A file row the fast tier writes while the build runs is newer than the watermark,
    so it reads stale against the build instead of current with its edges; a pass that
    finds the tier current re-stamps it (`restamp_current`)."""
    import importlib

    w = importlib.import_module(f"server.code.workers.{worker}")
    steps: list[str] = []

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
    await w._run_repo(repo, repo_config(org="org", namespace="n"), getattr(w, result)())
    assert steps == ["stamp", "target", f"restamp {w.PRODUCER} {w.WATERMARK} c {_STAMP}"]
