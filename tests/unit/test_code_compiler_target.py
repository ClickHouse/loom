"""A compiler tier follows the branch head in the entry's mirror, not the
parser tier's `git_head` watermark: a parser backlog does not hold the
compiled index back. Before the first index it waits; a mirror that cannot
answer falls back to `git_head`."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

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

    repo.get_state.side_effect = get_state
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
    repo.set_state.assert_awaited_with("org", "code-py", py_w.WATERMARK, head)


_STAMP = "stamp"  # restamp_current passes it through as it is


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("newer_row", "branch", "head", "restamped"),
    [
        (True, "main", "target", True),
        (False, "main", "target", False),  # nothing reads stale by age: no write
        (True, "main", "moved", False),  # the branch moved since the pass read it
        (True, "main", None, False),  # the mirror cannot answer
        (True, "", "target", False),  # no branch: the target is `git_head`
    ],
    ids=["current", "nothing-stale", "moved", "unreadable", "no-branch"],
)
async def test_a_current_pass_restamps_only_while_the_mirror_still_names_its_target(
    tmp_path: Path, newer_row: bool, branch: str, head: str | None, restamped: bool
) -> None:
    """A row written before the pass's stamp holds a change of a commit the mirror had,
    so it is in the target only while the mirror's head, read after the stamp, is the
    target; `git_head` moves after the rows of its commit, so it vouches for none."""
    from server.code.app.index import compiler_tier

    bare, first, target = _mirror(tmp_path)
    if head == "moved":
        target = first
    elif head is None:
        bare = tmp_path / "missing.git"
    repo = _repo(target)
    repo.paths_written_after.return_value = ["a/x.go"] if newer_row else []
    cfg = repo_config(org="org", namespace="code-go", git_branch=branch, git_dir=str(bare))
    await compiler_tier.restamp_current(repo, cfg, "go", "scip_commit_go", target, _STAMP)  # type: ignore[arg-type]
    if restamped:
        repo.set_state.assert_awaited_once_with(
            "org", "code-go", "scip_commit_go", target, updated_at=_STAMP
        )
    else:
        repo.set_state.assert_not_awaited()
    if branch:
        args = repo.paths_written_after.await_args
        assert args.args[:3] == ("org", "code-go", "scip_commit_go") and args.kwargs == {"limit": 1}


def test_the_stamp_is_the_margin_before_this_second(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime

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

    def stamp() -> str:
        steps.append("stamp")
        return _STAMP

    async def target(repo: Any, cfg: Any) -> str:
        steps.append("target")
        return "c" * 40

    async def restamp(repo: Any, cfg: Any, producer: str, key: str, at: str, stamp: str) -> None:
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
