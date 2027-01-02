"""The Python compiler-tier worker — only `python`
producers, watermark `scip_commit_py`, a first run is a full index, the
checkout moves to git_head from the LOCAL bare clone, the harness's JSON
delta is applied in-process, a missing checkout is skipped (no install
step: scip-python reads the tree)."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock, patch

import pytest

from server.code.app.index import compiler_tier, sandbox
from server.code.workers import scip_py_delta as w
from tests.unit.code_fixtures import entries_from_state, repo_config, rows_behind_replica


def _Cfg(**kw: Any) -> Any:
    return repo_config(**{"org": "org", "namespace": "code-py", "scip_producer": "python", **kw})


def _Ts() -> Any:
    return _Cfg(namespace="code-ts", scip_producer="typescript")


def _repo(git_head: str, scip_commit_py: str) -> AsyncMock:
    repo = AsyncMock()

    async def get_state(org, ns, key):
        return {"git_head": git_head, "scip_commit_py": scip_commit_py}.get(key, "")

    repo.get_state.side_effect = get_state
    entries_from_state(repo)
    repo.live_scip_rowed_paths.return_value = set()
    return repo


def _patched(repo, cfgs):
    return (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.code.domain.index.repos.configured_repos", return_value=cfgs),
    )


@pytest.mark.asyncio
async def test_only_python_producers_are_checked_and_a_current_tier_is_a_noop():
    repo = _repo("a" * 40, "a" * 40)
    p1, p2 = _patched(repo, [_Ts(), _Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert res.repos_checked == 1 and res.deltas_applied == 0
    assert not res.errors and not res.skipped


@pytest.mark.asyncio
async def test_missing_checkout_is_created(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(w.settings, "code_scip_checkout_dir", str(tmp_path / "nope"))
    monkeypatch.setattr(w.settings, "code_git_dir", str(tmp_path))
    repo = _repo("a" * 40, "")
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert (tmp_path / "nope" / ".git").is_dir()
    assert not any("checkout missing" in s for s in res.skipped)


@pytest.mark.asyncio
async def test_missing_binary_skips(monkeypatch, tmp_path: Path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    bare = tmp_path / "repo.git"
    bare.mkdir()
    monkeypatch.setattr(w.settings, "code_scip_checkout_dir", str(checkout))
    monkeypatch.setattr(w.settings, "code_git_dir", str(bare))
    monkeypatch.setattr(w.settings, "code_scip_python_path", str(tmp_path / "no-scip-python"))
    repo = _repo("a" * 40, "")
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert res.skipped and "scip-python missing" in res.skipped[0]
    assert not res.errors


@pytest.mark.asyncio
async def test_first_run_is_full_and_the_delta_is_applied(monkeypatch, tmp_path: Path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()  # no node_modules needed: scip-python reads the tree
    bare = tmp_path / "repo.git"
    bare.mkdir()
    monkeypatch.setattr(w.settings, "code_scip_checkout_dir", str(checkout))
    monkeypatch.setattr(w.settings, "code_git_dir", str(bare))
    monkeypatch.setattr(w.settings, "code_scip_python_path", sys.executable)
    monkeypatch.setattr(w.settings, "code_git_fetch_timeout_s", 7777.0)
    git_calls: list[tuple[str, ...]] = []
    git_kwargs: list[dict[str, Any]] = []

    async def fake_git(cwd, *args, **kw):
        git_calls.append(args)
        git_kwargs.append(kw)

    harness_calls: list[tuple[str, str]] = []

    async def fake_harness(co, base, head, delta_path, **_):
        harness_calls.append((base, head))
        delta_path.write_text(
            json.dumps(
                {
                    "delta_version": 1,
                    "commit": head,
                    "files": [
                        {
                            "path": "pkg/a.py",
                            "symbols": [{"qualified_name": "pkg.a::f", "kind": "function"}],
                            "edges": [],
                        }
                    ],
                }
            )
        )

    monkeypatch.setattr(w, "git", fake_git)
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    applied: list[tuple[str, list[str]]] = []

    async def fake_apply(repo, org, ns, delta, **_):
        applied.append((delta.commit, delta.deleted_files))
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=1, symbols_new=1)

    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    repo = _repo("b" * 40, "")
    # pkg/calls.py holds compiler edges alone, and the index has no document for it
    rows_behind_replica(repo, {"pkg/a.py", "pkg/calls.py"})
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert res.deltas_applied == 1 and not res.errors, res.errors
    assert harness_calls == [("--full", "b" * 40)]
    assert git_calls[0][:2] == ("fetch", "--recurse-submodules=no") and str(bare) in git_calls[0]
    assert git_calls[1] == ("checkout", "--force", "b" * 40)
    # the fetch and the forced checkout get the configured budget, not the helper default
    assert git_kwargs[0]["timeout_s"] == 7777.0
    assert git_kwargs[1]["timeout_s"] == 7777.0
    assert applied == [("b" * 40, ["pkg/calls.py"])]
    repo.set_state.assert_any_await(
        "org", "code-py", "scip_commit_py", "b" * 40, detail="", updated_at=ANY, past=ANY
    )


@pytest.mark.asyncio
async def test_no_python_change_in_window_advances_the_watermark(monkeypatch, tmp_path: Path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    bare = tmp_path / "repo.git"
    bare.mkdir()
    monkeypatch.setattr(w.settings, "code_scip_checkout_dir", str(checkout))
    monkeypatch.setattr(w.settings, "code_git_dir", str(bare))
    monkeypatch.setattr(w.settings, "code_scip_python_path", sys.executable)

    async def fake_git(cwd, *args, **kw):
        return None

    async def fake_harness(co, base, head, delta_path, **_):
        assert base == "a" * 40  # a seeded watermark: the window, not a full index

    monkeypatch.setattr(w, "git", fake_git)
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    repo = _repo("b" * 40, "a" * 40)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert res.deltas_applied == 0 and not res.errors
    repo.set_state.assert_any_await(
        "org", "code-py", "scip_commit_py", "b" * 40, detail="", updated_at=ANY, past=ANY
    )


@pytest.mark.asyncio
async def test_a_refused_delta_holds_the_tier_until_the_cap_is_raised(monkeypatch, tmp_path: Path):
    """A full run whose delta is over a cap fails the tier; the next pass at the same
    commit and caps runs no harness and keeps the record; a raised cap runs it again."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    bare = tmp_path / "repo.git"
    bare.mkdir()
    monkeypatch.setattr(w.settings, "code_scip_checkout_dir", str(checkout))
    monkeypatch.setattr(w.settings, "code_git_dir", str(bare))
    monkeypatch.setattr(w.settings, "code_scip_python_path", sys.executable)
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 3)

    async def fake_git(cwd, *args, **kw):
        return None

    runs: list[str] = []

    async def fake_harness(co, base, head, delta_path, **_):
        runs.append(head)
        files = [{"path": "pkg/a.py", "symbols": [], "edges": []}]
        delta_path.write_text(json.dumps({"delta_version": 1, "commit": head, "files": files}))

    async def fake_apply(repo, org, ns, delta, **_):
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=1)

    monkeypatch.setattr(w, "git", fake_git)
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    state = {"git_head": "b" * 40}
    repo = _repo("b" * 40, "")

    async def get_state(org, ns, key):
        return state.get(key, "")

    async def set_state(org, ns, key, value, detail="", *, updated_at=None, past=None):
        state[key] = value

    repo.get_state.side_effect = get_state
    repo.set_state.side_effect = set_state
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        refused = await w.run_pass()
        held = await w.run_pass()
        health = json.loads(state["tier_health:python"])
        monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 6_000_000)
        raised = await w.run_pass()
    assert refused.errors and "FileRefused" in refused.errors[0]
    assert held.skipped == [f"code-py: delta refused at {'b' * 12}; held until its inputs change"]
    assert not held.errors and runs == ["b" * 40, "b" * 40]
    assert (health["kind"], health["failed_passes"]) == ("file_refused", 1)
    assert raised.deltas_applied == 1 and not raised.errors
    assert state["scip_commit_py"] == "b" * 40
    assert json.loads(state["tier_health:python"])["state"] == "ok"


def _held_tier(monkeypatch, tmp_path: Path, state: dict[str, str]) -> tuple[AsyncMock, list[str]]:
    """A Python entry whose harness writes a delta over the node cap at `b…` and an
    empty one at any other commit; `state` is the entry's `code_index_state`."""
    for d in ("checkout", "repo.git"):
        (tmp_path / d).mkdir()
    monkeypatch.setattr(w.settings, "code_scip_checkout_dir", str(tmp_path / "checkout"))
    monkeypatch.setattr(w.settings, "code_git_dir", str(tmp_path / "repo.git"))
    monkeypatch.setattr(w.settings, "code_scip_python_path", sys.executable)
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 10)
    runs: list[str] = []

    async def fake_git(cwd, *args, **kw):
        return None

    async def fake_harness(co, base, head, delta_path, **_):
        runs.append(head)
        n = 5 if head == "b" * 40 else 0
        files = [{"path": f"pkg/m{i}.py", "symbols": [], "edges": []} for i in range(n)]
        delta_path.write_text(json.dumps({"delta_version": 1, "commit": head, "files": files}))

    async def fake_apply(repo, org, ns, delta, **_):
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=0)

    monkeypatch.setattr(w, "git", fake_git)
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    repo = _repo("", "")

    async def get_state(org, ns, key):
        return state.get(key, "")

    async def set_state(org, ns, key, value, detail="", *, updated_at=None, past=None):
        state[key] = value

    repo.get_state.side_effect = get_state
    repo.set_state.side_effect = set_state
    return repo, runs


@pytest.mark.asyncio
async def test_a_moved_base_releases_the_hold(monkeypatch, tmp_path: Path):
    """A refusal over the window `a…b` holds; once another writer moves the watermark
    (a full run, a batch apply, a cleared base), the window is another one and runs."""
    state = {"git_head": "b" * 40, "scip_commit_py": "a" * 40}
    repo, runs = _held_tier(monkeypatch, tmp_path, state)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        refused = await w.run_pass()
        held = await w.run_pass()
        held_runs = list(runs)
        state["scip_commit_py"] = "g" * 40
        moved = await w.run_pass()
    assert refused.errors and "FileRefused" in refused.errors[0]
    assert held.skipped and held_runs == ["b" * 40]
    assert not moved.skipped and runs == ["b" * 40, "b" * 40]


@pytest.mark.asyncio
async def test_a_branch_pushed_back_to_a_refused_commit_is_not_held(monkeypatch, tmp_path: Path):
    """Refused at `b…`, applied at `c…`, then the branch is force-pushed back to `b…`:
    the tier's index is `c…`'s, so the window `c…b` runs instead of the old hold."""
    state = {"git_head": "b" * 40, "scip_commit_py": "a" * 40}
    repo, runs = _held_tier(monkeypatch, tmp_path, state)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        await w.run_pass()
        state["git_head"] = "c" * 40
        applied = await w.run_pass()
        state["git_head"] = "b" * 40
        back = await w.run_pass()
    assert applied.deltas_applied == 1 and state["scip_commit_py"] == "c" * 40
    assert not back.skipped and runs == ["b" * 40, "c" * 40, "b" * 40]


def test_harness_env_and_registry(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(w.settings, "code_scip_python_path", str(tmp_path / "bin" / "scip-python"))
    env = w._harness_env(tmp_path / "delta.json", _Cfg())
    assert env["SCIP_PYTHON"].endswith("/bin/scip-python") and env["PATH"].startswith(
        str(tmp_path / "bin")
    )
    assert env["DELTA_OUT"].endswith("delta.json") and env["SCIP_PYTHON_HEAP_MB"] == "16384"
    assert w.WATERMARK == "scip_commit_py" and w.PRODUCER == "python"
    from server.code.workers.scip_apply import watermark_key_for

    assert watermark_key_for("scip-python") == w.WATERMARK, (
        "the apply worker and this one share the key"
    )


def test_harness_env_passes_only_the_named_variables(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(w.settings, "code_scip_python_path", str(tmp_path / "scip-python"))
    monkeypatch.setenv("PIP_TOKEN", "t0k")
    monkeypatch.setenv("OTHER_TOKEN", "nope")
    monkeypatch.setattr(w.settings, "code_tier_env_passthrough", "PIP_TOKEN")
    env = w._harness_env(tmp_path / "delta.json", _Cfg())
    assert env["PIP_TOKEN"] == "t0k" and "OTHER_TOKEN" not in env
    assert "PIP_TOKEN" not in w._harness_env(tmp_path / "delta.json", _Cfg(source="registry"))


@pytest.mark.asyncio
@pytest.mark.parametrize(("base", "move"), [("", "full"), ("a" * 40, "delta")])
async def test_a_full_run_waits_out_a_held_fence_and_a_delta_run_does_not(
    monkeypatch, tmp_path: Path, base: str, move: str
):
    """A first run indexed the whole tree, which the next pass would index again, so its
    move waits out a held file-rows fence (`move_after_full_run`); a window's delta is
    cheap to apply again, so its move does not wait (`move_watermark`)."""
    from server.code.app.index import scip_delta
    from server.code.app.index.scip_delta import ScipApplyStats

    for name in ("checkout", "repo.git"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(w.settings, "code_scip_checkout_dir", str(tmp_path / "checkout"))
    monkeypatch.setattr(w.settings, "code_git_dir", str(tmp_path / "repo.git"))
    monkeypatch.setattr(w.settings, "code_scip_python_path", sys.executable)

    async def fake_harness(co, base, head, delta_path, **_):
        delta_path.write_text(json.dumps({"delta_version": 1, "commit": head, "files": []}))

    moves: list[str] = []

    async def moved(kind: str, *args: Any) -> None:
        moves.append(f"{kind} {args[3]} {args[4][:1]}")

    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(scip_delta, "apply_delta", AsyncMock(return_value=ScipApplyStats()))
    monkeypatch.setattr(scip_delta, "move_after_full_run", lambda *a, **kw: moved("full", *a))
    monkeypatch.setattr(scip_delta, "move_watermark", lambda *a, **kw: moved("delta", *a))
    repo = _repo("b" * 40, base)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert res.deltas_applied == 1 and not res.errors, res.errors
    assert moves == [f"{move} python b"]


# Where a repository job runs: (sandbox probed available, under Seatbelt).
_WHERE = {"sandbox": (True, False), "plain": (False, False), "seatbelt": (True, True)}


@pytest.mark.parametrize(
    ("where", "heap", "limit", "job", "logs"),
    [
        ("sandbox", 16384, 16384, "12288", 1),
        ("sandbox", 12288, 16384, "12288", 0),
        ("sandbox", 8192, 16384, "8192", 0),
        ("sandbox", 8192, 8192, "6144", 1),
        ("plain", 16384, 8192, "16384", 0),
        ("seatbelt", 16384, 8192, "16384", 0),
    ],
)
def test_the_heap_is_held_under_the_sandboxs_data_limit(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    where: str,
    heap: int,
    limit: int,
    job: str,
    logs: int,
) -> None:
    """Inside the sandbox on Linux a heap at each process's data limit is never reached:
    the kernel refuses node's memory first and it aborts with std::bad_alloc, naming no
    setting. So the job gets at most three quarters of the limit, logged once for the
    same values however many passes read it. A plain child and a Seatbelt job have no
    data limit and get the heap as set."""
    monkeypatch.setattr(sandbox, "_available", _WHERE[where][0])
    monkeypatch.setattr(sandbox, "_SEATBELT", _WHERE[where][1])
    monkeypatch.setattr(compiler_tier, "_heap_caps_logged", set())
    monkeypatch.setattr(w.settings, "code_scip_python_path", str(tmp_path / "scip-python"))
    monkeypatch.setattr(w.settings, "code_scip_py_heap_mb", heap)
    monkeypatch.setattr(w.settings, "code_sandbox_memory_mb", limit)
    with caplog.at_level(logging.INFO, logger=compiler_tier.logger.name):
        envs = [w._harness_env(tmp_path / "delta.json", _Cfg()) for _ in range(2)]
    assert [env["SCIP_PYTHON_HEAP_MB"] for env in envs] == [job, job]
    capped = [r.getMessage() for r in caplog.records if "heap capped" in r.getMessage()]
    message = (
        f"LOOM_CODE_SCIP_PY_HEAP_MB={heap}: heap capped at {job} MiB, three quarters of "
        "LOOM_CODE_SANDBOX_MEMORY_MB"
    )
    assert capped == [message] * logs
