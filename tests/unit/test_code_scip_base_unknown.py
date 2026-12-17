"""A window whose base commit the checkout no longer has (history rewritten)
cannot be diffed. The harness exits BASE_UNKNOWN_EXIT, and the worker clears
the tier's watermark so the next run indexes in full, instead of retrying
the same window forever. The Go worker's own diff, read in the bare clone, must
not read a git failure as "no Go change" and advance the watermark past the
window."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from server.code.app.index import compiler_tier as shared
from server.code.app.index.output_mask import Unmasked
from server.code.workers import scip_go_delta as go_w
from server.code.workers import scip_py_delta as py_w
from tests.unit.code_fixtures import entries_from_state, repo_config


def test_exit_3_is_base_unknown_and_other_exits_stay_plain_errors() -> None:
    assert isinstance(
        shared.harness_failure(shared.BASE_UNKNOWN_EXIT, "gone", Unmasked(b"gone")),
        shared.BaseUnknown,
    )
    err = shared.harness_failure(1, "boom", Unmasked(b"boom"))
    assert not isinstance(err, shared.BaseUnknown) and "harness exit 1: boom" in str(err)


def _Cfg(**kw: Any) -> Any:
    return repo_config(**{"org": "org", "namespace": "code-py", "scip_producer": "python", **kw})


def _repo() -> AsyncMock:
    repo = AsyncMock()

    async def get_state(org, ns, key):
        return {"git_head": "b" * 40, "scip_commit_py": "a" * 40}.get(key, "")

    repo.get_state.side_effect = get_state
    entries_from_state(repo)  # no upload wrote the watermark
    return repo


@pytest.mark.asyncio
async def test_the_python_worker_clears_its_watermark_on_base_unknown(
    monkeypatch, tmp_path: Path
) -> None:
    (tmp_path / "checkout").mkdir()
    (tmp_path / "repo.git").mkdir()
    monkeypatch.setattr(py_w.settings, "code_scip_checkout_dir", str(tmp_path / "checkout"))
    monkeypatch.setattr(py_w.settings, "code_git_dir", str(tmp_path / "repo.git"))
    monkeypatch.setattr(py_w.settings, "code_scip_python_path", sys.executable)

    async def fake_git(cwd, *args, **kw):
        return None

    async def gone(*a, **kw):
        raise shared.harness_failure(shared.BASE_UNKNOWN_EXIT, "base aaaa not found", Unmasked(b""))

    monkeypatch.setattr(py_w, "git", fake_git)
    monkeypatch.setattr(py_w, "_run_harness", gone)
    repo = _repo()
    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.code.domain.index.repos.configured_repos", return_value=[_Cfg()]),
    ):
        res = await py_w.run_pass()
    cleared = [c for c in repo.set_state.await_args_list if c.args[2:4] == (py_w.WATERMARK, "")]
    # `code.index_status` returns the detail: the harness output stays in the log.
    assert cleared and cleared[0].kwargs["detail"] == "base unknown"
    assert any("indexes in full" in e for e in res.errors)
    assert res.deltas_applied == 0


def _checkout(tmp_path: Path) -> tuple[Path, str, str]:
    co = tmp_path / "co"
    co.mkdir()

    def run(*a: str) -> str:
        return subprocess.run(
            ["git", *a], cwd=co, check=True, capture_output=True, text=True
        ).stdout.strip()

    run("init", "-q", "-b", "main")
    (co / "a.go").write_text("package a\n")
    run("add", "a.go")
    run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "one")
    first = run("rev-parse", "HEAD")
    (co / "b.go").write_text("package a\n")
    run("add", "b.go")
    run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "two")
    return co, first, run("rev-parse", "HEAD")


def test_go_changed_paths_reads_the_window_and_names_an_unknown_base(tmp_path: Path) -> None:
    co, first, head = _checkout(tmp_path)
    assert asyncio.run(go_w._changed_paths(co, first, head)) == ["b.go"]
    with pytest.raises(shared.BaseUnknown):
        asyncio.run(go_w._changed_paths(co, "c" * 40, head))


@pytest.mark.asyncio
async def test_a_go_window_with_an_unknown_base_never_advances_the_watermark(
    monkeypatch, tmp_path: Path
) -> None:
    co, _first, head = _checkout(tmp_path)

    async def fake_git(cwd, *args, **kw):
        return None

    monkeypatch.setattr(go_w, "git", fake_git)
    monkeypatch.setattr(go_w, "_resolve_paths", lambda cfg: (co, tmp_path, None))
    repo = AsyncMock()

    async def get_state(org, ns, key):
        return {"git_head": head, go_w.WATERMARK: "d" * 40}.get(key, "")

    repo.get_state.side_effect = get_state
    entries_from_state(repo)  # no upload wrote the watermark
    cfg = _Cfg(namespace="code-go", scip_producer="go", git_dir=str(co / ".git"))

    with pytest.raises(shared.BaseUnknown):
        await go_w._run_repo(repo, cfg, go_w.CodeScipGoDeltaResult())
    writes = [c.args[2:4] for c in repo.set_state.await_args_list]
    assert (go_w.WATERMARK, head) not in writes
    # the full run that follows lists no deletion: the window's stay owed
    assert (go_w.DELETED_SINCE, json.dumps(["d" * 40])) in writes


class _State:
    """code_index_state over a dict of key -> (value, detail, version): a write lands one
    version past the key's newest row, or one past `past`, and under FINAL the highest
    version is the key's row."""

    def __init__(self, **values: str) -> None:
        self.rows = {key: (value, "", 5) for key, value in values.items()}
        self.writes: list[tuple[str, str, int | None]] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.rows.get(key, ("", "", 0))[0]

    async def get_state_entry(self, org: str, ns: str, key: str) -> dict[str, Any] | None:
        if key not in self.rows:
            return None
        value, detail, version = self.rows[key]
        return {"value": value, "detail": detail, "version": version}

    async def set_state(
        self,
        org: str,
        ns: str,
        key: str,
        value: str,
        detail: str = "",
        *,
        past: Any = None,
        **_kw: Any,
    ) -> int:
        version = (self.rows.get(key, ("", "", 0))[2] + 2) if past is None else past + 1
        self.writes.append((key, value, past))
        if version > self.rows.get(key, ("", "", 0))[2]:
            self.rows[key] = (value, detail, version)
        return version

    def publish(self, key: str, commit: str) -> None:
        """An uploaded batch moves `key`: past every row, its batch id in the detail."""
        self.rows[key] = (commit, "batch-c", self.rows[key][2] + 4)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("producer", "watermark"),
    [("python", "scip_commit_py"), ("go", "scip_commit_go")],
    ids=["python", "go"],
)
@pytest.mark.parametrize("published", [False, True], ids=["unmoved", "published"])
async def test_a_base_unknown_reset_leaves_a_batch_that_published_while_the_pass_built(
    producer: str, watermark: str, published: bool
) -> None:
    """The pass read the watermark at A before it built, and its base is gone. A batch
    that published C meanwhile keeps C and its batch id: the reset runs under the pass's
    claim, which finds C's row and gives the reset up, and the entry is skipped. Without
    one, the reset clears the watermark one version past the row the pass read."""
    from server.code.workers.scip_py_delta import CodeScipPyDeltaResult

    state = _State(git_head="b" * 40, **{watermark: "a" * 40})

    async def run_repo(repo: Any, cfg: Any, result: Any) -> None:
        await shared.read_watermark(repo, cfg, watermark)
        if published:
            state.publish(watermark, "c" * 40)
        raise shared.harness_failure(shared.BASE_UNKNOWN_EXIT, "base gone", Unmasked(b""))

    cfg = _Cfg(namespace="n", scip_producer=producer)
    with (
        patch("server.code.store.index.CodeRepo", return_value=state),
        patch("server.code.domain.index.repos.configured_repos", return_value=[cfg]),
        patch.object(shared, "worker_owns", AsyncMock(return_value=True)),
        patch.object(shared.erasing, "being_erased", AsyncMock(return_value=False)),
    ):
        result = await shared.run_tier(
            f"code_scip_{producer}_delta", producer, watermark, CodeScipPyDeltaResult(), run_repo
        )
    if published:
        assert state.rows[watermark] == ("c" * 40, "batch-c", 9)
        assert result.skipped == [f"n: {watermark} {shared.BUILD_SUPERSEDED}"]
        assert result.errors == [] and state.writes == []
    else:
        assert state.rows[watermark] == ("", "base unknown", 6)
        assert state.writes == [(watermark, "", 5)]
        assert any("indexes in full" in e for e in result.errors)


@pytest.mark.asyncio
@pytest.mark.parametrize("published", [False, True], ids=["unmoved", "published"])
async def test_a_module_failure_clear_leaves_a_batch_that_published_since_the_read(
    published: bool,
) -> None:
    """A Go pass read the watermark at A, and a module failure no retry key names clears it
    before the pass builds. A batch that published C since the read keeps C: the clear
    reads the row again and gives the pass up, writing nothing. Without one, the clear
    lands one version past the row read, and the pass builds from the row it wrote."""
    from server.code.app.index import entry_lock as el

    state = _State(**{go_w.WATERMARK: "a" * 40})
    cfg = _Cfg(namespace="n", scip_producer="go")
    async with el.tier_rows(go_w.WATERMARK, cfg.org, cfg.namespace):
        read = await shared.read_watermark(state, cfg, go_w.WATERMARK)
        if published:
            state.publish(go_w.WATERMARK, "c" * 40)
        clear = go_w._clear_for_module_failure(state, cfg, read.commit, [], read.version)
        if published:
            with pytest.raises(el.BuildSuperseded):
                await clear
            assert state.writes == [] and state.rows[go_w.WATERMARK][0] == "c" * 40
            return
        kept, cleared = await clear
        assert kept == ["a" * 40] and cleared == 6
        assert state.rows[go_w.WATERMARK] == ("", "module failure", 6)
        await el.claim_tier_rows(state, cfg.org, cfg.namespace)  # the row it wrote


@pytest.mark.asyncio
@pytest.mark.parametrize("published", [False, True], ids=["unmoved", "published"])
async def test_a_jvm_note_clear_leaves_a_batch_that_published_since_the_read(
    published: bool,
) -> None:
    """A JVM pass read the watermark at A, and a note whose inputs changed clears it before
    the pass builds (`_rebuild_every_root`). A batch that published C since the read keeps
    C: the clear reads the row again and gives the pass up, writing nothing. Without one,
    the clear lands one version past the row read, and the pass builds from the row it
    wrote."""
    from server.code.app.index import entry_lock as el
    from server.code.workers import scip_jvm_delta as jvm_w

    state = _State(**{jvm_w.WATERMARK: "a" * 40})
    cfg = _Cfg(namespace="n", scip_producer="jvm")
    async with el.tier_rows(jvm_w.WATERMARK, cfg.org, cfg.namespace):
        read = await shared.read_watermark(state, cfg, jvm_w.WATERMARK)
        if published:
            state.publish(jvm_w.WATERMARK, "c" * 40)
        noted: Any = {jvm_w.WATERMARK: {"value": read.commit, "updated_at": None}}
        clear = jvm_w._rebuild_every_root(state, cfg, noted, None, read.version)
        if published:
            with pytest.raises(el.BuildSuperseded):
                await clear
            assert state.writes == [] and state.rows[jvm_w.WATERMARK][0] == "c" * 40
            return
        assert await clear == 6
        assert state.rows[jvm_w.WATERMARK] == ("", "note inputs changed", 6)
        await el.claim_tier_rows(state, cfg.org, cfg.namespace)  # the row it wrote
