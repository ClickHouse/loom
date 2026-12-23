"""A compiler tier follows the branch head in the entry's mirror, not the
parser tier's `git_head` watermark: a parser backlog does not hold the
compiled index back. Before the first index it waits; a mirror that cannot
answer falls back to `git_head`."""

from __future__ import annotations

import subprocess
import sys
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
    repo.live_scip_rowed_paths.return_value = set()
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
    repo.set_state.assert_awaited_with(
        "org", "code-py", py_w.WATERMARK, head, detail="", updated_at=ANY, past=ANY
    )


_STAMP = datetime(2026, 1, 1, 12, 0, 0)  # the pass's own stamp, which restamp_current writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("named", "parts", "claimed"),
    [("pass:" + "b" * 40, 0, True), ("batch-1", 0, True), ("batch-1", 2, False), ("", 0, False)],
    ids=["pass", "expired-batch", "live-batch", "none"],
)
async def test_a_current_pass_claims_first_when_an_apply_did_not_move(
    monkeypatch: pytest.MonkeyPatch, named: str, parts: int, claimed: bool
) -> None:
    """A pass that finds its tier current claims the tier's rows before it restamps when
    the tier's `applying_key` names an apply whose move is owed and that no pass applies
    again: a pass's apply that its move did not follow, or a batch whose parts expired, so
    the claim marks the files that apply wrote. A batch pending with every part in, or no
    name, claims nothing here."""
    from server.code.app.index import compiler_tier, entry_lock

    target, key = "t" * 40, "scip_commit_ts"
    entries = {
        key: {"value": target, "detail": "", "updated_at": _STAMP, "version": 41},
        f"{key}_applying": {"value": named},
    }

    async def state_entry(org: str, ns: str, k: str) -> dict[str, Any] | None:
        return entries.get(k)

    repo = _repo(target)
    repo.get_state_entry.side_effect = state_entry
    repo.get_scip_batch.return_value = {
        "status": "pending",
        "total_parts": 2,
        "producer": "scip-typescript",
    }
    repo.scip_parts_received.return_value = parts
    claim = AsyncMock()
    monkeypatch.setattr(entry_lock, "claim_tier_rows", claim)
    cfg = repo_config(org="org", namespace="code")
    await compiler_tier.restamp_current(repo, cfg, "typescript", key, target, _STAMP)
    assert claim.await_count == int(claimed)


_BATCH = {"detail": "batch-1"}  # a batch's watermark: its detail names the batch
_MOVED = {"value": "u" * 40}
# a native pass's move names its apply (`entry_lock.pass_move_detail`), no batch
_PASS = {"detail": '{"batch":"pass:' + "t" * 40 + '","digest":""}'}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("newer", "other", "entry", "producer", "written"),
    [
        (True, False, {}, "go", True),
        (False, False, {}, "go", False),  # nothing reads stale by age
        (True, True, {}, "go", False),  # a newer row holds another commit
        (True, False, {"updated_at": _STAMP}, "go", False),  # the stamp would not move
        (True, False, _MOVED, "go", False),  # it moved on before the pass read it
        (True, False, None, "go", False),  # it was cleared since
        (True, False, _BATCH, "go", False),  # a Go batch vouches for its modules only
        (True, False, _BATCH, "typescript", True),  # a batch's, its id kept
        (True, False, _PASS, "go", True),  # a Go pass's move vouches for every module
    ],
    ids=["target-rows", "nothing-stale", "another-commit", "not-forward", "moved", "gone"]
    + ["go-batch", "batch", "go-pass"],
)
async def test_a_current_pass_restamps_only_rows_its_target_holds(
    monkeypatch: pytest.MonkeyPatch,
    newer: bool,
    other: bool,
    entry: dict[str, Any] | None,
    producer: str,
    written: bool,
) -> None:
    """A row written before the pass's stamp and indexed at the target holds what the
    build compiled. A newer row indexed at another commit, which a fast tier on another
    host may write from a mirror ahead of this one, keeps the stamp where it is, and so
    does a watermark that moved before the pass read it, or that a Go batch wrote. The
    restamp takes no fence: it keeps the entry's detail and writes one version past the
    entry it read, which a batch that publishes since outranks
    (`test_code_scip_tier_watermark`)."""
    from server.code.app.index import compiler_tier
    from server.code.store.index import base as store_base
    from server.core.ch import sequential_reads_active

    target, key = "t" * 40, f"scip_commit_{producer}"
    repo = _repo(target)
    read = {"value": target, "detail": "", "updated_at": _STAMP - timedelta(minutes=10)}
    read["version"] = 41

    def fence(*_: Any, **__: Any) -> Any:
        raise AssertionError("a restamp takes no fence")

    async def state_entry(*a: Any) -> dict[str, Any] | None:
        assert a in (("org", "code", key), ("org", "code", f"{key}_applying"))
        assert sequential_reads_active()  # a move on another host is seen
        if a[2] != key:
            return None  # no pass's apply waits for its move
        return None if entry is None else {**read, **entry}

    async def written_after(*a: Any, limit: int, other_than: str = "") -> list[str]:
        assert a == ("org", "code", key, producer) and limit == 1
        assert other_than in ("", target)
        assert sequential_reads_active()  # a row another host inserted is seen
        return ["a/x"] if newer and (other or not other_than) else []

    monkeypatch.setattr(store_base, "file_rows_fence", fence)
    repo.get_state_entry.side_effect = state_entry
    repo.paths_written_after.side_effect = written_after
    cfg = repo_config(org="org", namespace="code")
    await compiler_tier.restamp_current(repo, cfg, producer, key, target, _STAMP)
    reads = [c.args for c in repo.get_state_entry.await_args_list]
    current = entry is not None and entry.get("value", target) == target
    assert reads == [("org", "code", key), *([("org", "code", f"{key}_applying")] * current)]
    if written:
        detail = (entry or {}).get("detail", "")
        repo.set_state.assert_awaited_once_with(
            "org", "code", key, target, detail, updated_at=_STAMP, past=41
        )
    else:
        repo.set_state.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ahead", "write_s", "written"),
    [(0, 60.0, True), (1, 60.0, False), (-(10**12), 0.0, False)],
    ids=["landed", "in-flight", "unbounded"],
)
async def test_a_restamp_writes_only_a_version_no_write_can_still_take(
    monkeypatch: pytest.MonkeyPatch, ahead: int, write_s: float, written: bool
) -> None:
    """A write that read the watermark row can still land one version past it, as the
    previous build's move does when ClickHouse's clock is not past the row, until its read
    has run to its deadline (30 s), its insert's describe and send ladders have made every
    attempt twice over (2 x 3 x (30 + 0.5 + 60 + 0.5) s), the reconnects (60 s) and the
    servers' clock margin (60 s) have passed: the restamp, which writes that version,
    writes only once that much time lies between it and the restamp's read, leaves the
    stamp as it is until then, and never writes while a ClickHouse class has no deadline."""
    from server.code.app.index import compiler_tier
    from server.core.past_time import record_bound_ns

    for name, value in (
        ("ch_timeout_read_s", 30.0),
        ("ch_timeout_write_s", write_s),
        ("ch_replica_bound_retries", 2),
        ("ch_pool_wait_ms", 500),
    ):
        monkeypatch.setattr(compiler_tier.settings, name, value)
    now = datetime(2026, 12, 1, 12, 0, 0)
    version = record_bound_ns(now - timedelta(seconds=696)) - 1 + ahead
    target, key = "t" * 40, "scip_commit_ts"
    repo = _repo(target)
    old = _STAMP - timedelta(minutes=10)
    entry = {"value": target, "detail": "", "updated_at": old, "version": version}

    async def state_entry(org: str, ns: str, k: str) -> dict[str, Any] | None:
        return entry if k == key else None  # no apply waits for its move

    repo.get_state_entry.side_effect = state_entry

    async def written_after(*a: Any, limit: int, other_than: str = "") -> list[str]:
        return [] if other_than else ["a/x.ts"]

    repo.paths_written_after.side_effect = written_after
    monkeypatch.setattr(compiler_tier, "naive_utc_now", lambda: now)
    cfg = repo_config(org="org", namespace="code")
    await compiler_tier.restamp_current(repo, cfg, "typescript", key, target, _STAMP)
    if written:
        repo.set_state.assert_awaited_once_with(
            "org", "code", key, target, "", updated_at=_STAMP, past=version
        )
    else:
        repo.set_state.assert_not_awaited()


def test_the_stamp_is_the_margin_before_this_second(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index import compiler_tier

    now = datetime(2026, 12, 1, 12, 0, 0)
    monkeypatch.setattr(compiler_tier, "naive_utc_now_seconds", lambda: now)
    assert compiler_tier.target_stamp() == now - compiler_tier.CLOCK_MARGIN


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("worker", "result", "fence_first"),
    [
        ("scip_ts_delta", "CodeScipTsDeltaResult", True),
        ("scip_go_delta", "CodeScipGoDeltaResult", True),
        ("scip_py_delta", "CodeScipPyDeltaResult", False),
        ("scip_delta", "CodeScipDeltaResult", False),
    ],
)
@pytest.mark.parametrize("held", [False, True], ids=["settled", "fence-held"])
async def test_a_native_pass_stamps_its_watermark_before_it_reads_its_target(
    monkeypatch: pytest.MonkeyPatch, worker: str, result: str, fence_first: bool, held: bool
) -> None:
    """A file row the fast tier writes while a TypeScript or Go build runs is newer than
    the watermark, so it reads stale against the build instead of current with its edges;
    a pass that finds the tier current re-stamps it (`restamp_current`). Between the stamp
    and the target such a pass takes and gives up the file-rows fence, so every row
    stamped before the stamp is there for those reads; a held fence holds it before it
    reads anything (`FileRowsHeld`). The Python and C++ passes stamp a build's watermark
    when they move it (`move_watermark`), and a row the fast tier writes from the build's
    commit after that stamp reads stale too: a pass that finds the tier current takes the
    stamp before it reads its target, and the fence after it read the target and the
    watermark, before the restamp reads; a held fence holds it there."""
    import importlib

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
    before = ["stamp"] if fence_first else ["stamp", "target"]
    if held:
        with pytest.raises(store_base.FileRowsHeld, match="the file-rows fence of 'org/n'"):
            await w._run_repo(repo, cfg, getattr(w, result)())
        assert steps == before
        return
    await w._run_repo(repo, cfg, getattr(w, result)())
    fenced = ["fence [('org', 'n')]", "target"] if fence_first else ["fence [('org', 'n')]"]
    assert steps == [*before, *fenced, f"restamp {w.PRODUCER} {w.WATERMARK} c {_STAMP}"]
