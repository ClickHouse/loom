"""code_scip_full seeds and re-indexes one due entry per pass; code_crossref
runs once per git_head."""

from __future__ import annotations

import asyncio
import os
import select
import sys
import time
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from server.code.app.index import disk_reserve
from server.code.app.index import scip_full as full_index_app
from server.code.app.index.disk_reserve import DiskReserveReached
from server.code.app.index.output_mask import Unmasked
from server.code.app.index.scip_delta import ScipApplyStats
from server.code.store.index import CodeRepo
from server.code.workers import crossref, scip_full
from server.core.ch import sequential_reads_active
from server.embedding.embedder import served_model_label
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.code_fixtures import ample_disk_space, repo_config
from tests.unit.test_cli_backfill_second_pass import _backfill, _harness, _Interrupted


@pytest.fixture(autouse=True)
def _lock_dir(monkeypatch, tmp_path):
    from server.settings import settings
    from tests.unit.claims_fake import held_leases

    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path / "locks"))
    held_leases(monkeypatch)


@pytest.fixture(autouse=True)
def _ample_free_space(monkeypatch):
    ample_disk_space(monkeypatch)


def _cfg(tmp_path: Path, ns: str) -> Any:
    (tmp_path / "bare.git").mkdir(exist_ok=True)
    return repo_config(
        org="o",
        namespace=ns,
        scip_producer="clang",
        git_dir=str(tmp_path / "bare.git"),
        scip_checkout_dir=str(tmp_path / f"checkout-{ns}"),
    )


def _repo(state: dict[tuple[str, str], str]) -> AsyncMock:
    repo = AsyncMock()

    async def get_state(org, ns, key):
        return state.get((ns, key), "")

    async def set_state(org, ns, key, value, detail=""):
        state[(ns, key)] = value

    async def get_states(org, ns, keys):
        return {k: state[(ns, k)] for k in keys if (ns, k) in state}

    repo.get_state.side_effect = get_state
    repo.get_states.side_effect = get_states
    repo.set_state.side_effect = set_state
    return repo


async def _full_pass(tmp_path, monkeypatch, state, cfgs) -> tuple[Any, AsyncMock]:
    from server.settings import settings

    clang = tmp_path / "scip-clang"
    clang.touch()
    monkeypatch.setattr(settings, "code_scip_clang_path", str(clang))
    run = AsyncMock(return_value=(ScipApplyStats(), ""))
    monkeypatch.setattr(scip_full, "full_index", run)
    with (
        patch("server.code.store.index.CodeRepo", return_value=_repo(state)),
        patch("server.code.domain.index.repos.configured_repos", return_value=cfgs),
    ):
        return await scip_full.run_pass(), run


@pytest.mark.asyncio
async def test_an_unseeded_entry_gets_its_first_index_and_a_checkout(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, "code-a")
    res, run = await _full_pass(tmp_path, monkeypatch, {("code-a", "git_head"): "a" * 40}, [cfg])
    assert res.deltas_applied == 1 and not res.errors
    assert (tmp_path / "checkout-code-a" / ".git").is_dir()
    assert run.await_args.args[5] == "a" * 40


@pytest.mark.asyncio
async def test_one_entry_per_pass(tmp_path, monkeypatch):
    state = {("code-a", "git_head"): "a" * 40, ("code-b", "git_head"): "b" * 40}
    cfgs = [_cfg(tmp_path, "code-a"), _cfg(tmp_path, "code-b")]
    res, run = await _full_pass(tmp_path, monkeypatch, state, cfgs)
    assert res.deltas_applied == 1 and run.await_count == 1


@pytest.mark.asyncio
async def test_a_recent_full_run_is_not_due(tmp_path, monkeypatch):
    now = str(int(time.time()) - 7 * 3600)
    state = {
        ("code-a", "git_head"): "a" * 40,
        ("code-a", "scip_commit"): "a" * 40,
        ("code-a", "scip_full_at"): now,
        ("code-a", "scip_full_done_at"): now,
    }
    res, run = await _full_pass(tmp_path, monkeypatch, state, [_cfg(tmp_path, "code-a")])
    assert run.await_count == 0 and res.deltas_applied == 0


@pytest.mark.asyncio
async def test_a_week_old_full_run_is_due(tmp_path, monkeypatch):
    week = str(int(time.time()) - 8 * 24 * 3600)
    state = {
        ("code-a", "git_head"): "a" * 40,
        ("code-a", "scip_commit"): "a" * 40,
        ("code-a", "scip_full_at"): week,
        ("code-a", "scip_full_done_at"): week,
    }
    _, run = await _full_pass(tmp_path, monkeypatch, state, [_cfg(tmp_path, "code-a")])
    assert run.await_count == 1


@pytest.mark.asyncio
async def test_without_scip_clang_the_entry_is_a_skip(tmp_path, monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "code_scip_clang_path", str(tmp_path / "absent"))
    run = AsyncMock()
    monkeypatch.setattr(scip_full, "full_index", run)
    with (
        patch(
            "server.code.store.index.CodeRepo",
            return_value=_repo({("code-a", "git_head"): "a" * 40}),
        ),
        patch(
            "server.code.domain.index.repos.configured_repos",
            return_value=[_cfg(tmp_path, "code-a")],
        ),
    ):
        res = await scip_full.run_pass()
    assert run.await_count == 0 and "scip-clang missing" in res.skipped[0]


@pytest.mark.asyncio
async def test_crossref_runs_once_per_git_head(tmp_path, monkeypatch):
    from server.code.domain.extract import crossref as extract

    state = {("code-a", "git_head"): "a" * 40}
    run = AsyncMock(return_value=extract.CrossrefResult())
    monkeypatch.setattr(extract, "run_crossref_pass", run)
    with (
        patch("server.code.store.index.CodeRepo", return_value=_repo(state)),
        patch(
            "server.code.domain.index.repos.configured_repos",
            return_value=[_cfg(tmp_path, "code-a")],
        ),
    ):
        first = await crossref.run_pass()
        second = await crossref.run_pass()
    assert first.passes_run == 1 and second.passes_run == 0
    assert state[("code-a", "crossref_commit")] == "a" * 40


@pytest.mark.asyncio
async def test_a_failed_ownership_read_fails_only_its_crossref_entry(tmp_path, monkeypatch):
    """Crossref reads the head and tree of an entry that names Go, and the read fails. That
    is the entry's error, and the next entry, which names clang, still gets its pass."""
    from server.code.domain.extract import crossref as extract

    state = {("code-b", "git_head"): "b" * 40}
    monkeypatch.setattr(
        extract, "run_crossref_pass", AsyncMock(return_value=extract.CrossrefResult())
    )
    repo = _repo(state)

    async def states(org, ns, keys):
        if ns == "code-a":
            raise RuntimeError("manifest read timed out")
        return {k: state[(ns, k)] for k in keys if (ns, k) in state}

    repo.get_states.side_effect = states
    go_entry = repo_config(org="o", namespace="code-a", scip_producer="go")
    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch(
            "server.code.domain.index.repos.configured_repos",
            return_value=[go_entry, _cfg(tmp_path, "code-b")],
        ),
    ):
        result = await crossref.run_pass()
    assert result.passes_run == 1 and state[("code-b", "crossref_commit")] == "b" * 40
    assert result.errors == ["code-a: RuntimeError: manifest read timed out"]


_REG = [{"name": "abc", "path": "src/f.cpp"}]
_USES = [{"test_path": "tests/queries/t.sql", "names": ["abc"]}]


async def _crossref_over(
    cfg: Any, state: dict[str, str], during: dict[str, str] | None = None, reads: Any = None
) -> tuple[Any, AsyncMock, list[bool]]:
    """A crossref pass over a store whose chunks link t.sql to f.cpp, or over the chunk reads
    of `reads`. `during` lands in the state while the pass reads the chunks. The last item:
    whether each read was sequential."""
    repo, sequential = AsyncMock(), []

    async def uses(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        sequential.append(sequential_reads_active())
        state.update(during or {})
        return _USES

    async def get_states(_o: str, _n: str, keys: list[str]) -> dict[str, str]:
        sequential.append(sequential_reads_active())
        return {k: state[k] for k in keys if k in state}

    async def set_state(_o: str, _n: str, key: str, value: str, detail: str = "") -> None:
        state[key] = value

    repo.get_states.side_effect = get_states
    repo.set_state.side_effect = set_state
    repo.crossref_registrations.return_value = _REG
    repo.crossref_test_uses.side_effect = uses
    if reads is not None:
        repo.crossref_registrations = reads.crossref_registrations
        repo.crossref_test_uses = reads.crossref_test_uses
    repo.live_paths_present.return_value = {"CMakeLists.txt"}
    repo.live_paths_named.return_value = []
    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.code.domain.index.repos.configured_repos", return_value=[cfg]),
    ):
        return await crossref.run_pass(), repo, sequential


A, B = "a" * 40, "b" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("writer", "when"),
    [
        *product(["shipped", "local"], ["before", "during", "began-and-ended"]),
        ("backfill", "before"),
        ("backfill", "during"),
    ],
)
async def test_crossref_links_no_test_over_rows_of_two_commits(
    tmp_path, writer: str, when: str
) -> None:
    """B's rows land in part under the head A, before the pass reads or while it does, or B
    lands whole while it reads. The link holds at neither commit, so none is written and A is
    not recorded. The next pass, with B landed, links and records B."""
    external = writer == "shipped"
    cfg = repo_config(
        org="o",
        namespace="code-a",
        scip_producer="clang" if not external else "",
        git_dir=str(tmp_path / "bare.git"),
        indexer="external" if external else "local",
    )
    begun = {
        "shipped": {"index_shipment_unfinished": "batch-b"},
        "local": {"commit_slice": f"{A}..{B}:1"},
        "backfill": {"backfill_cursor:index": "64"},
    }[writer]
    landed = {
        "git_head": B,
        "index_shipment": "batch-b",
        "index_shipment_unfinished": "",
        "commit_slice": "",
        "backfill_cursor:index": "",
    }
    state = {"git_head": A, **(begun if when == "before" else {})}
    during = {"before": {}, "during": begun, "began-and-ended": landed}[when]
    result, repo, _ = await _crossref_over(cfg, state, during)
    assert result.errors == []
    assert repo.write_crossref_links.await_count == 0
    assert "crossref_commit" not in state
    state.update(landed)
    _, repo, _ = await _crossref_over(cfg, state)
    assert repo.write_crossref_links.await_count == 1
    assert state["crossref_commit"] == B


@pytest.mark.parametrize("declined", [False, True], ids=["edges", "no-edges"])
def test_crossref_waits_for_a_backfill_interrupted_in_its_first_batch(
    monkeypatch, tmp_path, declined: bool
) -> None:
    """The run ends after its first rows and before its first cursor. The index then holds
    B's f.cpp and A's t.sql, which link at neither commit."""
    paths = ["src/f.cpp", "tests/queries/t.sql"]
    store, plan = _harness(monkeypatch, tmp_path, paths)
    cfg, state = _cfg(tmp_path, "code-a"), store.state
    state["git_head"] = A
    plan["fail_batch"] = paths[0]
    with pytest.raises(_Interrupted):
        _backfill(no_edges_second_pass=declined)
    _, repo, _ = asyncio.run(_crossref_over(cfg, state))
    assert repo.write_crossref_links.await_count == 0
    assert "crossref_commit" not in state
    plan["fail_batch"] = None
    assert _backfill(no_edges_second_pass=declined) == 0
    _, repo, _ = asyncio.run(_crossref_over(cfg, state))
    assert repo.write_crossref_links.await_count == 1
    assert state["crossref_commit"] == state["git_head"] == "f" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize("landed", range(4))
async def test_crossref_runs_after_a_first_index_interrupted_as_it_ends(
    tmp_path, landed: int
) -> None:
    """The worker stops once `landed` of the first index's closing writes are in. The next
    pass ends the index when no head is named yet, and crossref records the head."""
    from server.code.app.index import bootstrap as bs

    cfg = _cfg(tmp_path, "code-a")
    state, left = {bs.CURSOR_KEY: "1"}, [landed]

    async def set_states(_o: str, _n: str, values: dict[str, str], **_k: Any) -> None:
        if not left:
            state.update(values)
        elif left[0] == 0:
            raise _Interrupted
        else:
            left[0] -= 1
            state.update(values)

    async def set_state(org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        await set_states(org, ns, {key: value})

    store = AsyncMock(chunk_embed_coverage=AsyncMock(return_value=(1, 1)))
    store.set_state.side_effect, store.set_states.side_effect = set_state, set_states
    store.all_state.return_value = {}
    with patch("server.code.app.index.producer_inference.commit_producers", return_value=["clang"]):
        store.get_states.side_effect = lambda _o, _n, keys: {
            k: state[k] for k in keys if k in state
        }
        with pytest.raises(_Interrupted):
            await bs._finish(cfg, store, B, 1)
        left.clear()
        if not state.get("git_head"):
            await bs._finish(cfg, store, B, 1)
    _, repo, _ = await _crossref_over(cfg, state)
    assert repo.write_crossref_links.await_count == 1
    assert state["crossref_commit"] == B


def test_a_backfill_of_the_indexed_commit_ends_a_first_index_left_with_its_cursor(
    monkeypatch, tmp_path
) -> None:
    """An older build stopped between the head and the cursor of a first index: every file is
    in at A and the cursor counts them all. `loom code backfill --commit A` reads no file,
    leaves the head at A though the branch tip is past it and clears the cursor."""
    from server.cli import code_backfill
    from server.code.app.index import gitrepo

    real_head = code_backfill._backfill_head
    paths = ["src/f.cpp", "tests/queries/t.sql"]
    store, plan = _harness(monkeypatch, tmp_path, paths)
    monkeypatch.setattr(code_backfill, "_backfill_head", real_head)
    monkeypatch.setattr(code_backfill, "_fetch_entry", AsyncMock())
    monkeypatch.setattr(gitrepo, "resolve_commit", AsyncMock(side_effect=lambda _dir, sha: sha))
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=B))
    cfg, state = _cfg(tmp_path, "code-a"), store.state
    state |= {"git_head": A, "backfill_cursor:index": str(len(paths))}
    _, repo, _ = asyncio.run(_crossref_over(cfg, state))
    assert repo.write_crossref_links.await_count == 0
    assert _backfill(commit=A) == 0
    assert plan["batches"] == []
    assert (state["git_head"], state["backfill_cursor:index"]) == (A, "")
    _, repo, _ = asyncio.run(_crossref_over(cfg, state))
    assert repo.write_crossref_links.await_count == 1
    assert state["crossref_commit"] == A


def test_crossref_reads_no_row_of_a_second_label(monkeypatch, tmp_path) -> None:
    """At A t.sql calls abc. B drops t.sql and its f.cpp registers abc. A backfill of B under
    `+ctx2` ends in its first batch, so rows of both commits stand side by side. The pass
    over A reads the served label alone: it links nothing and records A."""
    paths = ["src/f.cpp", "tests/queries/t.sql"]
    store, plan = _harness(monkeypatch, tmp_path, paths)
    cfg, state = _cfg(tmp_path, "code-a"), store.state
    state["git_head"] = A
    plan["fail_batch"] = paths[0]
    with pytest.raises(_Interrupted):
        _backfill(embedding_model_suffix="+ctx2")
    assert state["backfill_cursor:index+ctx2"] == "0"
    served = served_model_label(settings.embedding_model)

    def under(label: str, rows: list[dict[str, Any]]) -> Any:
        """`rows` for a statement that reads `label`, or that names no label."""

        def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return rows if params.get("model", label) == label else []

        return answer

    ch = RecordingCH()
    ch.on("AS test_path", under(served, _USES))
    ch.on("any(path) AS path", under(f"{served}+ctx2", _REG))
    _, repo, _ = asyncio.run(_crossref_over(cfg, state, reads=CodeRepo(ch)))
    assert repo.write_crossref_links.await_count == 0
    assert state["crossref_commit"] == A


@pytest.mark.asyncio
async def test_crossref_reads_past_a_lagging_replica(tmp_path) -> None:
    _, _, sequential = await _crossref_over(_cfg(tmp_path, "code-a"), {"git_head": A})
    assert sequential and all(sequential)


@pytest.mark.asyncio
async def test_crossref_with_no_registration_records_no_head_that_moved() -> None:
    """A half applied shipment may hold no registration yet: that is no answer for A."""
    from server.code.domain.extract import crossref as extract

    async def moved() -> bool:
        return False

    store = AsyncMock()
    store.crossref_registrations.return_value = []
    assert (await extract.run_crossref_pass(store, "o", "n", "m", still=moved)).moved


@pytest.mark.asyncio
async def test_every_hours_zero_only_seeds(tmp_path, monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "code_scip_full_every_hours", 0)
    state = {("code-a", "git_head"): "a" * 40, ("code-a", "scip_commit"): "a" * 40}
    _, run = await _full_pass(tmp_path, monkeypatch, state, [_cfg(tmp_path, "code-a")])
    assert run.await_count == 0


@pytest.mark.asyncio
async def test_the_full_run_gets_the_configured_jobs_and_timeout(tmp_path, monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "code_scip_clang_jobs", 3)
    monkeypatch.setattr(settings, "code_scip_full_timeout_seconds", 1234)
    state = {("code-a", "git_head"): "a" * 40}
    _, run = await _full_pass(tmp_path, monkeypatch, state, [_cfg(tmp_path, "code-a")])
    assert run.await_args.kwargs == {"timeout_s": 1234, "jobs": 3}


@pytest.mark.parametrize(
    ("flag", "worker"),
    [("code_scip_full_enabled", "code_scip_full"), ("code_crossref_enabled", "code_crossref")],
)
def test_the_c_tier_workers_follow_their_flags(monkeypatch, flag: str, worker: str) -> None:
    from server.settings import settings
    from server.workers.registry import enabled_workers

    monkeypatch.setattr(settings, "code_scip_full_interval_seconds", 120)
    monkeypatch.setattr(settings, "code_crossref_interval_seconds", 240)
    monkeypatch.setattr(settings, flag, True)
    specs = {w.name: w for w in enabled_workers()}
    assert specs[worker].interval_seconds == {"code_scip_full": 120, "code_crossref": 240}[worker]
    monkeypatch.setattr(settings, flag, False)
    assert worker not in {w.name for w in enabled_workers()}


@pytest.mark.asyncio
async def test_a_failed_full_run_still_ends_the_pass(tmp_path, monkeypatch):
    """A failure is the pass's one entry too: the next due entry is not started
    with what is left of the deadline."""
    from server.code.app.index.scip_full import FullIndexFailed
    from server.settings import settings

    clang = tmp_path / "scip-clang"
    clang.touch()
    monkeypatch.setattr(settings, "code_scip_clang_path", str(clang))
    run = AsyncMock(side_effect=FullIndexFailed(2, "cmake failed"))
    monkeypatch.setattr(scip_full, "full_index", run)
    state = {("code-a", "git_head"): "a" * 40, ("code-b", "git_head"): "b" * 40}
    with (
        patch("server.code.store.index.CodeRepo", return_value=_repo(state)),
        patch(
            "server.code.domain.index.repos.configured_repos",
            return_value=[_cfg(tmp_path, "code-a"), _cfg(tmp_path, "code-b")],
        ),
    ):
        res = await scip_full.run_pass()
    assert run.await_count == 1 and len(res.errors) == 1


def test_the_work_dir_is_made_where_the_setting_says(tmp_path, monkeypatch) -> None:
    from server.code.app.index.scip_full import work_dir
    from server.settings import settings

    monkeypatch.setattr(settings, "code_scip_work_dir", "")
    assert work_dir() is None
    monkeypatch.setattr(settings, "code_scip_work_dir", str(tmp_path / "scip-work"))
    assert work_dir() == str(tmp_path / "scip-work") and (tmp_path / "scip-work").is_dir()


def test_a_crashed_runs_work_dir_is_removed_and_a_live_one_kept(tmp_path, monkeypatch) -> None:
    import os

    from server.code.app.index.scip_full import work_dir
    from server.settings import settings

    root = tmp_path / "scip-work"
    old, live = root / "scip_full_old", root / "scip_delta_live"
    old.mkdir(parents=True)
    live.mkdir()
    day_ago = time.time() - 25 * 3600
    os.utime(old, (day_ago, day_ago))
    monkeypatch.setattr(settings, "code_scip_work_dir", str(root))
    work_dir()
    assert not old.exists() and live.exists()


def test_a_checkout_in_the_work_dir_is_no_crashed_run(tmp_path, monkeypatch) -> None:
    """An entry can keep its checkout in the work directory under a run's prefix."""
    import os

    from server.code.app.index.scip_full import work_dir
    from server.code.domain.index import repos

    old = tmp_path / "scip_checkout"
    old.mkdir()
    day_ago = time.time() - 25 * 3600
    os.utime(old, (day_ago, day_ago))
    monkeypatch.setattr(settings, "code_scip_work_dir", str(tmp_path))
    monkeypatch.setattr(
        repos, "configured_repos", lambda: [repo_config(scip_checkout_dir=str(old))]
    )
    work_dir()
    assert old.exists()


@pytest.mark.asyncio
async def test_a_killed_weekly_run_is_retried_after_six_hours_not_a_week(tmp_path, monkeypatch):
    """The start is stamped and the pod is replaced mid-run: no completion was
    recorded, so the entry is due again once the retry window has passed."""
    hour = 3600
    week_ago = str(int(time.time()) - 8 * 24 * hour)
    state = {
        ("code-a", "git_head"): "a" * 40,
        ("code-a", "scip_commit"): "a" * 40,
        ("code-a", "scip_full_done_at"): week_ago,
        ("code-a", "scip_full_at"): str(int(time.time()) - hour),
    }
    cfgs = [_cfg(tmp_path, "code-a")]
    _, run = await _full_pass(tmp_path, monkeypatch, state, cfgs)
    assert run.await_count == 0
    state[("code-a", "scip_full_at")] = str(int(time.time()) - 7 * hour)
    _, run = await _full_pass(tmp_path, monkeypatch, state, cfgs)
    assert run.await_count == 1


@pytest.mark.asyncio
async def test_a_checkout_another_process_holds_is_a_skip_that_starts_no_run(
    tmp_path, monkeypatch
) -> None:
    """The checkout's lock is taken once the tier accepted the checkout, before the run
    stamps its start: an entry whose checkout a git job of another process holds is not
    held back for the retry window once that job is gone."""
    import fcntl

    from server.code.app.index.compiler_tier import resolve_checkout
    from server.code.app.index.git_locks import CHECKOUT_LOCK

    cfg = _cfg(tmp_path, "code-a")
    checkout, _, missing = resolve_checkout(cfg, full_index_app.PRODUCER)
    assert missing is None
    held = os.open(checkout / ".git" / CHECKOUT_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    state = {("code-a", "git_head"): "a" * 40}
    try:
        res, run = await _full_pass(tmp_path, monkeypatch, state, [cfg])
    finally:
        os.close(held)
    assert res.skipped == ["code-a: checkout held (another process runs git in it)"]
    assert run.await_count == 0 and res.started == 0 and not res.errors
    res, run = await _full_pass(tmp_path, monkeypatch, state, [cfg])
    assert run.await_count == 1 and res.started == 1


@pytest.mark.asyncio
async def test_a_failed_run_restarts_the_retry_window_at_its_end(tmp_path, monkeypatch) -> None:
    """A run that fails at its timeout hours after it started is not due again
    on the next pass."""
    state: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(full_index_app, "move_checkout", AsyncMock())
    monkeypatch.setattr(
        full_index_app,
        "run_full_harness",
        AsyncMock(return_value=(124, "timed out", Unmasked(b"timed out"))),
    )
    monkeypatch.setattr(settings, "code_scip_work_dir", "")
    ticks = [1000.0, 1000.0 + 8 * 3600]
    monkeypatch.setattr(
        full_index_app.time, "time", lambda: ticks.pop(0) if len(ticks) > 1 else ticks[0]
    )
    with pytest.raises(full_index_app.FullIndexFailed):
        await full_index_app.full_index(
            _repo(state),
            _cfg(tmp_path, "code-a"),
            tmp_path,
            tmp_path,
            tmp_path,
            "a" * 40,
            timeout_s=1,
        )
    assert state[("code-a", "scip_full_at")] == str(int(1000 + 8 * 3600))
    assert ("code-a", "scip_full_done_at") not in state


def test_harness_tools_write_their_temp_files_beside_the_delta(tmp_path) -> None:
    import subprocess
    import sys

    from server.core.paths import SCIP_HARNESS_DIR

    out = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; echo "$TMPDIR"; "$2" -c "import tempfile; print(tempfile.mkstemp()[1])"',
            "harness-temp",
            str(SCIP_HARNESS_DIR / "lib.sh"),
            sys.executable,
        ],
        env={"PATH": "/usr/bin:/bin", "DELTA_OUT": str(tmp_path / "delta.json")},
        capture_output=True,
        text=True,
        check=True,
    )
    tmpdir, made = out.stdout.split()
    assert Path(tmpdir).parent == tmp_path and Path(made).parent == Path(tmpdir)


@pytest.fixture
def full_run(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    published = tmp_path / "published"
    published.write_text("accepted generation")
    state = SimpleNamespace(free=2**60)

    def disk_usage(path):
        return SimpleNamespace(free=state.free)

    async def apply(*args, **_):
        published.write_text("candidate generation")
        return "applied"

    monkeypatch.setattr(settings, "code_scip_work_dir", str(scratch))
    monkeypatch.setattr(full_index_app, "check_held", lambda: None)
    monkeypatch.setattr(full_index_app, "move_checkout", AsyncMock())
    monkeypatch.setattr(
        full_index_app,
        "run_full_harness",
        AsyncMock(return_value=(0, "complete", Unmasked(b"complete"))),
    )
    monkeypatch.setattr(full_index_app, "open_delta", lambda path: object())
    monkeypatch.setattr(full_index_app, "apply_delta", AsyncMock(side_effect=apply))
    monkeypatch.setattr(full_index_app, "mark_done", AsyncMock())
    monkeypatch.setattr(disk_reserve.shutil, "disk_usage", disk_usage)
    monkeypatch.setattr(settings, "code_disk_check_interval_s", 0.001)
    repo = SimpleNamespace(set_state=AsyncMock())
    cfg = SimpleNamespace(org="example", namespace="source")

    async def run(**kwargs):
        return await full_index_app.full_index(
            repo,
            cfg,
            checkout,
            tmp_path / "mirror",
            tmp_path / "compiler",
            "head",
            timeout_s=10,
            **kwargs,
        )

    return SimpleNamespace(
        run=run,
        state=state,
        checkout=checkout,
        scratch=scratch,
        published=published,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("free", [0, 5 * 1024**3])
async def test_low_space_refuses_before_checkout_or_harness(full_run, free):
    full_run.state.free = free
    with pytest.raises(DiskReserveReached, match="reserve") as exc:
        await full_run.run()
    # A reserve refusal is kind disk, whatever the message's words.
    assert exc.value.kind == "disk"
    full_index_app.move_checkout.assert_not_awaited()
    full_index_app.run_full_harness.assert_not_awaited()
    full_index_app.apply_delta.assert_not_awaited()
    full_index_app.mark_done.assert_not_awaited()
    assert full_run.published.read_text() == "accepted generation"
    assert list(full_run.scratch.iterdir()) == []


@pytest.mark.asyncio
async def test_space_drop_cancels_producer_before_temporary_cleanup(full_run, monkeypatch):
    started = asyncio.Event()
    stopped = asyncio.Event()
    delta_paths = []

    async def harness(checkout, compiler, delta_path, **kwargs):
        delta_paths.append(delta_path)
        started.set()
        full_run.state.free = 0
        try:
            await asyncio.Event().wait()
        finally:
            assert delta_path.parent.is_dir()
            stopped.set()

    monkeypatch.setattr(full_index_app, "run_full_harness", harness)
    with pytest.raises(DiskReserveReached, match="reserve"):
        async with asyncio.timeout(2):
            await full_run.run()
    assert started.is_set() and stopped.is_set()
    assert all(not path.parent.exists() for path in delta_paths)
    full_index_app.apply_delta.assert_not_awaited()
    full_index_app.mark_done.assert_not_awaited()
    assert full_run.published.read_text() == "accepted generation"


@pytest.mark.asyncio
async def test_pressure_at_harness_completion_does_not_publish(full_run, monkeypatch):
    async def harness(*args, **kwargs):
        full_run.state.free = 0
        return 0, "complete", Unmasked(b"complete")

    monkeypatch.setattr(full_index_app, "run_full_harness", harness)
    with pytest.raises(DiskReserveReached, match="reserve"):
        await full_run.run()
    full_index_app.apply_delta.assert_not_awaited()
    full_index_app.mark_done.assert_not_awaited()
    assert full_run.published.read_text() == "accepted generation"


@pytest.mark.asyncio
async def test_monitor_failure_during_final_sample_stays_unapplied(full_run, monkeypatch):
    owner = asyncio.current_task()
    produced = asyncio.Event()
    monitor_failed = asyncio.Event()

    async def harness(*args, **kwargs):
        produced.set()
        return 0, "complete", Unmasked(b"complete")

    async def check(paths):
        if not produced.is_set():
            return
        if asyncio.current_task() is owner:
            await monitor_failed.wait()
            return
        monitor_failed.set()
        raise DiskReserveReached("at or below the reserve")

    monkeypatch.setattr(full_index_app, "run_full_harness", harness)
    monkeypatch.setattr(disk_reserve, "check", check)
    with pytest.raises(DiskReserveReached, match="reserve"):
        async with asyncio.timeout(2):
            await full_run.run()
    assert monitor_failed.is_set()
    full_index_app.apply_delta.assert_not_awaited()
    full_index_app.mark_done.assert_not_awaited()
    assert full_run.published.read_text() == "accepted generation"
    assert list(full_run.scratch.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_volume", ["checkout", "scratch"])
async def test_each_writable_volume_is_checked(full_run, monkeypatch, failing_volume):
    def disk_usage(path):
        path = Path(path)
        low = (
            path == full_run.checkout
            if failing_volume == "checkout"
            else path.is_relative_to(full_run.scratch)
        )
        return SimpleNamespace(free=0 if low else 2**60)

    monkeypatch.setattr(disk_reserve.shutil, "disk_usage", disk_usage)
    with pytest.raises(DiskReserveReached, match="reserve") as exc:
        await full_run.run()
    assert exc.value.kind == "disk"
    full_index_app.move_checkout.assert_not_awaited()
    full_index_app.apply_delta.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refusal_rounds_free_space_down(monkeypatch, tmp_path):
    free = 5 * 1024**3 - 20 * 1024**2
    monkeypatch.setattr(disk_reserve.shutil, "disk_usage", lambda path: SimpleNamespace(free=free))
    with pytest.raises(DiskReserveReached, match=r"^4\.9 GiB free at "):
        await disk_reserve.check((tmp_path,))


@pytest.mark.asyncio
async def test_unreadable_free_space_fails_closed(full_run, monkeypatch):
    def unavailable(path):
        raise OSError("private volume detail")

    monkeypatch.setattr(disk_reserve.shutil, "disk_usage", unavailable)
    with pytest.raises(DiskReserveReached, match="cannot read the free space") as exc:
        await full_run.run()
    assert exc.value.kind == "unknown"
    assert "private volume detail" not in str(exc.value)
    full_index_app.move_checkout.assert_not_awaited()
    full_index_app.apply_delta.assert_not_awaited()


@pytest.mark.asyncio
async def test_sufficient_space_publishes_and_keeps_existing_success(full_run):
    assert await full_run.run() == ("applied", "complete")
    full_index_app.apply_delta.assert_awaited_once()
    full_index_app.mark_done.assert_awaited_once()
    assert full_run.published.read_text() == "candidate generation"
    assert list(full_run.scratch.iterdir()) == []


@pytest.mark.asyncio
async def test_checkout_pressure_refuses_before_harness(full_run, monkeypatch):
    async def move(*args):
        full_run.state.free = 0

    monkeypatch.setattr(full_index_app, "move_checkout", AsyncMock(side_effect=move))
    with pytest.raises(DiskReserveReached, match="reserve"):
        await full_run.run()
    full_index_app.move_checkout.assert_awaited_once()
    full_index_app.run_full_harness.assert_not_awaited()
    full_index_app.apply_delta.assert_not_awaited()
    assert list(full_run.scratch.iterdir()) == []


@pytest.mark.asyncio
async def test_caller_cancellation_waits_for_producer_cleanup(full_run, monkeypatch):
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def harness(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(full_index_app, "run_full_harness", harness)
    job = asyncio.create_task(full_run.run())
    try:
        async with asyncio.timeout(2):
            await started.wait()
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert stopped.is_set()
        assert list(full_run.scratch.iterdir()) == []
        full_index_app.apply_delta.assert_not_awaited()
    finally:
        if not job.done():
            job.cancel()
        await asyncio.gather(job, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="pidfd is Linux-only")
async def test_disk_pressure_uses_original_job_child_cleanup(full_run, monkeypatch, tmp_path):
    from server.code.app.index import sandbox

    pidfile = tmp_path / "child.pid"
    observed = {}

    def disk_usage(path):
        if pidfile.exists():
            text = pidfile.read_text()
            if text.isdigit():
                if "pidfd" not in observed:
                    observed["pidfd"] = os.pidfd_open(int(text))
                return SimpleNamespace(free=0)
        return SimpleNamespace(free=2**60)

    async def harness(*args, **kwargs):
        result = await sandbox.run_job(
            [
                sys.executable,
                "-c",
                "import os,pathlib,time; pathlib.Path("
                + repr(str(pidfile))
                + ").write_text(str(os.getpid())); time.sleep(30)",
            ],
            env={"PATH": os.defpath},
            timeout_s=10,
        )
        return result.returncode, result.stdout.decode(), Unmasked(result.stdout)

    monkeypatch.setattr(sandbox, "sandbox_available", lambda: False)
    monkeypatch.setattr(settings, "code_sandbox_required", False)
    monkeypatch.setattr(disk_reserve.shutil, "disk_usage", disk_usage)
    monkeypatch.setattr(full_index_app, "run_full_harness", harness)
    try:
        with pytest.raises(DiskReserveReached, match="reserve"):
            async with asyncio.timeout(3):
                await full_run.run()
        poll = select.poll()
        poll.register(observed["pidfd"], select.POLLIN)
        assert poll.poll(0), "the original job teardown must end its child"
        assert list(full_run.scratch.iterdir()) == []
        assert full_run.published.read_text() == "accepted generation"
        full_index_app.apply_delta.assert_not_awaited()
    finally:
        if "pidfd" in observed:
            os.close(observed["pidfd"])


@pytest.mark.asyncio
async def test_cancellation_during_the_first_check_closes_the_unstarted_work(monkeypatch):
    started = []

    async def work():
        started.append(True)

    async def cancelled(paths):
        raise asyncio.CancelledError

    monkeypatch.setattr(disk_reserve, "check", cancelled)
    pending = work()
    with pytest.raises(asyncio.CancelledError):
        await disk_reserve.guarded(pending, ())
    assert pending.cr_frame is None and started == []  # closed, never run nor left pending


@pytest.mark.parametrize("reserve", [0, -1, float("inf"), float("nan")])
def test_disk_reserve_is_positive_and_finite(reserve):
    from server.settings import Settings

    with pytest.raises(ValueError, match="code_min_free_disk_gb"):
        Settings(code_min_free_disk_gb=reserve)


@pytest.mark.parametrize("interval", [0, -1, 0.01, 61, float("inf"), float("nan")])
def test_disk_sampling_period_is_bounded(interval):
    from server.settings import Settings

    with pytest.raises(ValueError, match="code_disk_check_interval_s"):
        Settings(code_disk_check_interval_s=interval)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancellations", [1, 3])
async def test_caller_cancellation_during_disk_teardown_waits_for_cleanup(
    full_run, monkeypatch, cancellations
):
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_finished = asyncio.Event()
    interrupted = asyncio.Event()

    async def harness(checkout, compiler, delta_path, **kwargs):
        full_run.state.free = 0
        try:
            await asyncio.Event().wait()
        finally:
            assert delta_path.parent.is_dir()
            cleanup_started.set()
            try:
                await release_cleanup.wait()
            except asyncio.CancelledError:
                interrupted.set()
                raise
            cleanup_finished.set()

    monkeypatch.setattr(full_index_app, "run_full_harness", harness)
    job = asyncio.create_task(full_run.run())
    try:
        async with asyncio.timeout(2):
            await cleanup_started.wait()
            for _ in range(cancellations):
                job.cancel()
                await asyncio.sleep(0)
            release_cleanup.set()
            with pytest.raises(asyncio.CancelledError):
                await job
        assert not interrupted.is_set()
        assert cleanup_finished.is_set()
        assert list(full_run.scratch.iterdir()) == []
        assert full_run.published.read_text() == "accepted generation"
        full_index_app.apply_delta.assert_not_awaited()
        full_index_app.mark_done.assert_not_awaited()
    finally:
        release_cleanup.set()
        if not job.done():
            job.cancel()
        await asyncio.gather(job, return_exceptions=True)
