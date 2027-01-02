"""The Go compiler-tier worker — only `go` producers,
watermark `scip_commit_go`, a first run is a full per-module index, a
window maps its changed paths to the modules they fall under and runs the
harness over those only, an unbuildable module is named, not fatal."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import ANY, AsyncMock, patch

import pytest

from server.code.app.index.output_mask import Unmasked
from server.code.workers import scip_go_delta as w
from tests.unit.code_fixtures import repo_config, rows_behind_replica


def _Cfg(**kw: Any) -> Any:
    return repo_config(
        **{
            "org": "org",
            "namespace": "code-go",
            "scip_producer": "go",
            "exclude_generated": True,
            **kw,
        }
    )


def _Ts() -> Any:
    return _Cfg(namespace="code-ts", scip_producer="typescript")


def _repo(git_head: str, scip_commit_go: str) -> AsyncMock:
    repo = AsyncMock()

    async def get_state(org, ns, key):
        return {"git_head": git_head, "scip_commit_go": scip_commit_go}.get(key, "")

    async def get_state_entry(org, ns, key):
        value = await repo.get_state(org, ns, key)  # a test can replace its side effect
        return {"value": value, "detail": ""} if value else None

    repo.get_state.side_effect = get_state
    repo.get_state_entry.side_effect = get_state_entry
    return repo


def _patched(repo, cfgs):
    return (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.code.domain.index.repos.configured_repos", return_value=cfgs),
    )


def _host(monkeypatch, tmp_path: Path) -> tuple[Path, Path]:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    bare = tmp_path / "repo.git"
    bare.mkdir()
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "go").write_text("")
    (tools / "scip-go").write_text("")
    monkeypatch.setattr(w.settings, "code_scip_checkout_dir", str(checkout))
    monkeypatch.setattr(w.settings, "code_git_dir", str(bare))
    monkeypatch.setattr(w.settings, "code_scip_go_bin_dir", str(tools))
    monkeypatch.setattr(w.settings, "code_scip_go_path", "scip-go")
    return checkout, bare


def _built(
    out_dir: Path, head: str, modules: list[str], log: str, holds: tuple[str, ...] = ()
) -> Unmasked:
    """`log` as the harness prints it over `modules` (every module when empty), with what
    it writes beside it first: the delta of each of them it prints as `done <dir>`, which
    holds a document for each of `holds` under its directory, and the marker of each it
    skips with nothing to build (`skip <dir> (...)`)."""
    for line in log.splitlines():
        if not (found := re.fullmatch(r"(done|skip) (\S+)( \(.*\))?", line)):
            continue
        kind, module, why = found.groups()
        if (kind == "skip") != bool(why) or (modules and module not in modules):
            continue
        name = "" if module == "." else urllib.parse.quote(module, safe="")
        if kind == "skip":
            (out_dir / f"{name}.skip").touch()
        else:
            mine = [p for p in holds if module == "." or p.startswith(f"{module}/")]
            files = [{"path": p, "symbols": [], "edges": []} for p in mine]
            delta = {"delta_version": 1, "commit": head, "files": files}
            (out_dir / f"{name}.json").write_text(json.dumps(delta))
    return Unmasked(log.encode())


def _harness(log: str, holds: tuple[str, ...] = ()) -> AsyncMock:
    """A harness that prints `log` over the modules it is given (`_built`), whose deltas
    hold the documents `holds` names."""
    return AsyncMock(
        side_effect=lambda co, base, head, out, modules, cfg: _built(out, head, modules, log, holds)
    )


def test_modules_for_window_maps_paths_to_their_nearest_module() -> None:
    mods = ["", "svc", "svc/internal/tool", "lib"]
    changed = [
        "svc/main.go",
        "svc/internal/tool/x.go",
        "lib/go.sum",
        "docs/readme.md",
        "cmd/root.go",
        "svc/README.md",
    ]
    assert w.modules_for_window(changed, mods) == [".", "lib", "svc", "svc/internal/tool"]
    assert w.modules_for_window(["docs/x.md", "svc/ui/App.vue"], mods) == []
    assert w.modules_for_window(["other/x.go"], ["svc"]) == []  # no module above it
    # a `.GO` file reads against the Go watermark (`owns_path`), so its module runs
    assert w.modules_for_window(["svc/x.GO", "lib/y.Go"], mods) == ["lib", "svc"]


def test_a_changed_workspace_file_selects_every_module_in_its_directory_or_below() -> None:
    """The go command looks for a `go.work` from the module's directory up, so a `go.work`
    or `go.work.sum` a window added, changed or deleted reaches each module in its
    directory or below it, whether its `use` directives name the module (it builds against
    the workspace's modules and `replace` directives) or not (it is refused), with no Go
    file of the module changed. A module above it or beside it does not read it."""
    mods = ["", "svc", "svc/internal/tool", "lib", "tools/gen"]
    every = [".", "lib", "svc", "svc/internal/tool", "tools/gen"]
    assert w.modules_for_window(["go.work"], mods) == every
    assert w.modules_for_window(["go.work.sum"], mods) == every
    assert w.modules_for_window(["svc/go.work"], mods) == ["svc", "svc/internal/tool"]
    assert w.modules_for_window(["tools/go.work.sum"], mods) == ["tools/gen"]
    assert w.modules_for_window(["docs/go.work", "svc/notgo.work"], mods) == []


@pytest.mark.asyncio
async def test_a_module_file_change_in_a_workspace_selects_every_module_below_the_workspace(
    tmp_path: Path,
) -> None:
    """In workspace mode the go command runs MVS over the requirements of every module the
    `go.work` uses and applies their `replace` directives workspace-wide, so a change to
    `a/go.mod` or `a/go.sum` alone can move the edges of `b`. A `go.work` can use a module
    outside its directory (`use ../a`), and none is read, so the workspaces such a change
    can be in are the directories of every `go.work` the checkout tracks at the target or
    the window changed (`_sibling_workspaces`), and it selects every module in each or
    below it, over the modules the `go.work` uses: a module outside the directory reads no
    `go.work` there. Without one it selects its own module alone."""
    mods = ["a", "b", "lib", "tools/gen", "tools/x"]
    assert w.modules_for_window(["a/go.mod"], mods) == ["a"]
    assert w.modules_for_window(["a/go.mod"], mods, {""}) == mods
    assert w.modules_for_window(["tools/gen/go.sum"], mods, {"tools"}) == ["tools/gen", "tools/x"]
    assert w.modules_for_window(["a/go.mod"], mods, {"tools"}) == ["a", "tools/gen", "tools/x"]
    assert w._module_file_changed("b", {"a/go.mod"}, {""})
    assert not w._module_file_changed("b", {"a/go.mod"}, set())
    assert not w._module_file_changed("lib", {"tools/gen/go.mod"}, {"tools"})
    co = tmp_path / "co"
    (co / "tools").mkdir(parents=True)
    (co / "tools" / "go.work").write_text("go 1.22\n\nuse ./gen\nuse ../a\n")

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(co), *args], check=True, capture_output=True)

    git("init", "-q")
    git("add", "tools/go.work")
    assert await w._sibling_workspaces(co, {"tools/gen/go.mod", "a/x.go"}) == {"tools"}
    assert await w._sibling_workspaces(co, {"a/go.sum"}) == {"tools"}  # `use ../a`
    # one the window deleted, which the target lacks
    assert await w._sibling_workspaces(co, {"a/go.mod", "go.work"}) == {"", "tools"}
    assert await w._sibling_workspaces(co, {"a/x.go", "go.work"}) == set()


@pytest.mark.asyncio
async def test_a_window_that_changes_what_a_linked_module_file_reads_selects_its_module(
    tmp_path: Path,
) -> None:
    """`a/go.mod` is a link to `a/module.txt`: an edit of `module.txt` alone, which git
    reports as a change of that file, changes the `replace` the go command reads for `a`,
    so the module file counts as changed (`_linked_module_files`) and the window selects
    `a`. `d/go.mod` reads `lib/go.mod` through the link `d/conf`, and counts for a change of
    either, and the root `go.work`, a link to `work.txt`, for a change of that file. One
    whose file the window left as it was adds nothing, nor does one the window changed
    itself, which the window holds already; one that leads out of the checkout counts
    whatever the window changed, as no diff shows what it reads."""
    co = tmp_path / "co"
    for d in ("a", "b", "c", "d", "lib"):
        (co / d).mkdir(parents=True)
    (co / "a" / "module.txt").write_text("module example.com/a\n\nreplace dep => ../v1\n")
    (co / "a" / "go.mod").symlink_to("module.txt")
    (co / "b" / "go.mod").write_text("module example.com/b\n")
    (co / "c" / "go.mod").symlink_to(tmp_path / "outside.mod")
    (co / "lib" / "go.mod").write_text("module example.com/d\n")
    (co / "d" / "conf").symlink_to("../lib")
    (co / "d" / "go.mod").symlink_to("conf/go.mod")
    (co / "work.txt").write_text("go 1.22\n\nuse ./b\n")
    (co / "go.work").symlink_to("work.txt")
    dirs = ["a", "b", "c", "d"]

    async def linked(changed: list[str]) -> list[str]:
        # each directory the reads pass holds a link or the end they reach: no base read
        return await w._linked_module_files(co, changed, dirs, "f" * 40)

    assert await linked(["a/module.txt"]) == ["a/go.mod", "c/go.mod"]
    assert await linked(["b/x.go"]) == ["c/go.mod"]
    assert await linked(["a/go.mod", "c/go.mod"]) == []
    assert await linked(["lib/go.mod"]) == ["c/go.mod", "d/go.mod"]
    assert await linked(["d/conf"]) == ["c/go.mod", "d/go.mod"]
    assert await linked(["work.txt"]) == ["c/go.mod", "go.work"]
    assert await linked([]) == []
    changed = ["a/module.txt", *await linked(["a/module.txt"])]
    assert w.modules_for_window(changed, dirs) == ["a", "c"]


def _commit_all(co: Path, message: str) -> str:
    """Commit every file of the checkout `co`; the commit's sha."""
    from tests.unit.git_repo import git

    git(co, "add", "-A")
    git(co, "commit", "-qm", message)
    return git(co, "rev-parse", "HEAD").strip()


@pytest.mark.asyncio
async def test_a_window_that_turns_a_link_on_a_module_file_s_way_into_a_directory_selects_it(
    tmp_path: Path,
) -> None:
    """`a/go.mod` leads to `config/../module.txt` and `a/config` is a link to `../v1/dir`,
    so the go command reads `v1/module.txt` for `a`. A window that replaces `a/config` with
    a directory holding `.keep`, which git reports as those two paths, makes it read
    `a/module.txt`, whose `replace` differs: the walk passes `a/config` as a directory now,
    and the module file counts as changed, as the window selects `a`. A window from there
    that changes `v1/dir/.keep` leaves the read as it was."""
    from tests.unit.git_repo import git

    co = tmp_path / "co"
    for d in ("a", "v1/dir"):
        (co / d).mkdir(parents=True)
    git(co, "init", "-q", "-b", "main")
    (co / "v1" / "dir" / ".keep").write_text("")
    (co / "v1" / "module.txt").write_text("module example.com/a\n\nreplace dep => ../v1\n")
    (co / "a" / "module.txt").write_text("module example.com/a\n\nreplace dep => ../v2\n")
    (co / "a" / "go.mod").symlink_to("config/../module.txt")
    (co / "a" / "config").symlink_to("../v1/dir")
    base = _commit_all(co, "a go.mod read through a linked directory")
    (co / "a" / "config").unlink()
    (co / "a" / "config").mkdir()
    (co / "a" / "config" / ".keep").write_text("")
    head = _commit_all(co, "replace the link with a directory")
    changed = ["a/config", "a/config/.keep"]
    assert await w._linked_module_files(co, changed, ["a"], base) == ["a/go.mod"]
    assert w.modules_for_window([*changed, "a/go.mod"], ["a"]) == ["a"]
    assert await w._linked_module_files(co, ["v1/dir/.keep"], ["a"], head) == []


@pytest.mark.asyncio
async def test_a_window_that_adds_or_removes_a_directory_a_link_s_read_passes_selects_it(
    tmp_path: Path,
) -> None:
    """`a/go.mod` leads to `config/../module.txt`, so the go command reads it only while
    `a/config` is a directory. A window that deletes `a/config/.keep`, its one file, takes
    the directory away and the read ends at no file; one that adds it makes the read work,
    as the base held no directory there. Each selects `a`. An edit of a file in that
    directory, or of another module's file, leaves the read as it was and selects none."""
    from tests.unit.git_repo import git

    co = tmp_path / "co"
    (co / "a").mkdir(parents=True)
    git(co, "init", "-q", "-b", "main")
    (co / "a" / "module.txt").write_text("module example.com/a\n")
    (co / "a" / "x.go").write_text("package a\n")
    (co / "a" / "go.mod").symlink_to("config/../module.txt")
    without = _commit_all(co, "no directory on the way")
    (co / "a" / "config").mkdir()
    (co / "a" / "config" / ".keep").write_text("")
    with_dir = _commit_all(co, "the directory on the way")
    assert await w._linked_module_files(co, ["a/config/.keep"], ["a"], without) == ["a/go.mod"]
    (co / "a" / "config" / "note.txt").write_text("a note\n")
    _commit_all(co, "a note in the directory")
    assert await w._linked_module_files(co, ["a/config/note.txt"], ["a"], with_dir) == []
    assert await w._linked_module_files(co, ["a/x.go"], ["a"], with_dir) == []
    git(co, "rm", "-rq", "a/config")
    _commit_all(co, "remove the directory")
    assert await w._linked_module_files(co, ["a/config/.keep"], ["a"], with_dir) == ["a/go.mod"]


def test_module_files_names_the_go_files_of_the_modules_asked_for() -> None:
    mods = ["", "svc", "svc/internal/tool", "lib"]
    paths = [
        "svc/main.go",
        "svc/internal/tool/x.go",
        "svc/go.sum",
        "svc/README.md",
        "lib/y.Go",
        "cmd/root.go",
    ]
    assert w.module_files(paths, mods, {"svc"}) == ["svc/main.go"]
    assert w.module_files(paths, mods, {".", "lib"}) == ["cmd/root.go", "lib/y.Go"]
    assert w.module_files(paths, ["svc"], {"."}) == []  # no module above it


def test_watermark_key_and_registry_field() -> None:
    from server.code.workers.scip_apply import watermark_key_for

    assert watermark_key_for("scip-go") == "scip_commit_go" == w.WATERMARK
    assert watermark_key_for("go") == "scip_commit_go"
    assert watermark_key_for("scip-python") == "scip_commit_py"
    assert watermark_key_for("scip_harness") == "scip_commit"
    assert w.PRODUCER == "go"


@pytest.mark.asyncio
async def test_only_go_producers_are_checked_and_a_current_tier_is_a_noop():
    repo = _repo("a" * 40, "a" * 40)
    p1, p2 = _patched(repo, [_Ts(), _Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert res.repos_checked == 1 and res.deltas_applied == 0
    assert not res.errors and not res.skipped


@pytest.mark.asyncio
async def test_missing_toolchain_skips_with_the_reason(monkeypatch, tmp_path: Path):
    checkout, bare = _host(monkeypatch, tmp_path)
    (tmp_path / "bin" / "scip-go").unlink()
    repo = _repo("a" * 40, "")
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert res.skipped and "scip-go not found" in res.skipped[0]


@pytest.mark.asyncio
async def test_first_run_is_full_over_every_module_and_applies_each_delta(monkeypatch, tmp_path):
    checkout, bare = _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w.settings, "code_git_fetch_timeout_s", 7777.0)
    git_calls: list[tuple[str, ...]] = []
    git_kwargs: list[dict[str, Any]] = []

    async def fake_git(cwd, *args, **kw):
        git_calls.append(args)
        git_kwargs.append(kw)

    harness_calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        harness_calls.append((base, head, modules))
        for name in ("svc.json", "lib.json"):
            (out_dir / name).write_text(
                json.dumps(
                    {
                        "delta_version": 1,
                        "commit": head,
                        "files": [
                            {
                                "path": f"{name[:-5]}/a.go",
                                "symbols": [
                                    {"qualified_name": f"x/{name[:-5]}::F", "kind": "function"}
                                ],
                                "edges": [],
                            }
                        ],
                    }
                )
            )
        return Unmasked(b"done svc\nskip experiments/broken: go mod download failed: x\ndone lib\n")

    monkeypatch.setattr(w, "git", fake_git)
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    # a full run expects one delta per go.mod the checkout lists
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    applied: list[str] = []

    async def fake_apply(repo, org, ns, delta, **_):
        applied.append(delta.paths[0])
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=1, symbols_new=1)

    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    repo = _repo("b" * 40, "")
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert res.deltas_applied == 1 and res.modules_indexed == 2 and not res.errors, res.errors
    assert harness_calls == [("--full", "b" * 40, [])]  # no watermark: every module
    assert git_calls[0][:2] == ("fetch", "--recurse-submodules=no") and str(bare) in git_calls[0]
    assert git_calls[1] == ("checkout", "--force", "b" * 40)
    # the fetch and the forced checkout get the configured budget, not the helper default
    assert git_kwargs[0]["timeout_s"] == 7777.0
    assert git_kwargs[1]["timeout_s"] == 7777.0
    assert sorted(applied) == ["lib/a.go", "svc/a.go"]
    assert res.modules_skipped == ["code-go: experiments/broken: go mod download failed: x"]
    repo.set_state.assert_any_await(
        "org", "code-go", "scip_commit_go", "b" * 40, detail="", updated_at=ANY, past=ANY
    )
    # the module that would not build fails the tier's record; the pass is no error
    _org, _ns, key, value = repo.set_state.await_args.args[:4]
    assert key == "tier_health:go" and '"state": "failing"' in value


@pytest.mark.asyncio
async def test_a_window_runs_only_the_modules_it_touched(monkeypatch, tmp_path: Path):
    checkout, bare = _host(monkeypatch, tmp_path)

    async def fake_git(cwd, *args, **kw):
        return None

    async def fake_changed(co, base, head):
        return ["svc/internal/x.go", "svc/go.sum", "docs/a.md"]

    async def fake_module_dirs(co):
        return ["", "svc", "lib"]

    harness_calls: list[tuple[str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        harness_calls.append((base, modules))
        return Unmasked(b"done svc\n")

    monkeypatch.setattr(w, "git", fake_git)
    monkeypatch.setattr(w, "_changed_paths", fake_changed)
    monkeypatch.setattr(w, "_module_dirs", fake_module_dirs)
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    repo = _repo("b" * 40, "a" * 40)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert harness_calls == [("a" * 40, ["svc"])]
    assert res.deltas_applied == 1 and res.modules_indexed == 0 and not res.errors
    repo.set_state.assert_any_await(
        "org", "code-go", "scip_commit_go", "b" * 40, detail="", updated_at=ANY, past=ANY
    )


@pytest.mark.asyncio
async def test_no_go_change_in_window_advances_the_watermark_without_the_harness(
    monkeypatch,
    tmp_path: Path,
):
    checkout, bare = _host(monkeypatch, tmp_path)

    async def fake_git(cwd, *args, **kw):
        return None

    async def fake_changed(co, base, head):
        return ["docs/a.md", "helm/values.yaml"]

    async def fake_module_dirs(co):
        return ["", "svc"]

    async def fake_harness(*a, **k):
        raise AssertionError("harness must not run")

    monkeypatch.setattr(w, "git", fake_git)
    monkeypatch.setattr(w, "_changed_paths", fake_changed)
    monkeypatch.setattr(w, "_module_dirs", fake_module_dirs)
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    repo = _repo("b" * 40, "a" * 40)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert res.deltas_applied == 0 and not res.errors
    repo.set_state.assert_any_await(
        "org", "code-go", "scip_commit_go", "b" * 40, detail="", updated_at=ANY, past=ANY
    )


@pytest.mark.asyncio
async def test_a_changed_generated_rule_releases_a_refused_delta(monkeypatch, tmp_path: Path):
    """A delta refused over the node cap holds the entry; turning `exclude_generated`
    on, which shrinks the delta the harness writes, runs it again at the same commit."""
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 10)
    runs: list[bool] = []

    async def fake_git(cwd, *args, **kw):
        return None

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        runs.append(cfg.exclude_generated)
        n = 0 if cfg.exclude_generated else 5
        files = [{"path": f"lib/z{i}.pb.go", "symbols": [], "edges": []} for i in range(n)]
        (out_dir / "lib.json").write_text(
            json.dumps({"delta_version": 1, "commit": head, "files": files})
        )
        return Unmasked(b"done lib\n")

    async def fake_apply(repo, org, ns, delta, **_):
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=0)

    monkeypatch.setattr(w, "git", fake_git)
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib"]))
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    state = {"git_head": "b" * 40}
    repo = _repo("b" * 40, "")

    async def get_state(org, ns, key):
        return state.get(key, "")

    async def set_state(org, ns, key, value, detail="", updated_at=None, past=None):
        state[key] = value

    repo.get_state.side_effect = get_state
    repo.set_state.side_effect = set_state

    async def run(cfg: Any) -> Any:
        p1, p2 = _patched(repo, [cfg])
        with p1, p2:
            return await w.run_pass()

    refused = await run(_Cfg(exclude_generated=False))
    held = await run(_Cfg(exclude_generated=False))
    excluded = await run(_Cfg(exclude_generated=True))
    assert refused.errors and "FileRefused" in refused.errors[0]
    assert held.skipped and runs[:1] == [False]
    assert not excluded.errors and runs == [False, True]
    assert state["scip_commit_go"] == "b" * 40


def test_harness_env_carries_the_entrys_generated_rule_and_the_module_list(monkeypatch, tmp_path):
    """The selected modules go in a NUL-separated file, not a newline-joined variable: a
    module directory is a path, and one ending in a newline would be cut by the join."""
    monkeypatch.setenv("PATH", "/usr/local/go/bin:/host/go/bin:/usr/bin")
    monkeypatch.setattr(w.settings, "code_scip_go_bin_dir", str(tmp_path))
    monkeypatch.setattr(w.settings, "code_scip_go_private", "go.example.com")
    env = w._harness_env(tmp_path, ["svc", "svc/e\n"], _Cfg())
    assert "MODULES" not in env
    assert Path(env["MODULES_FILE"]).read_bytes() == b"svc\0svc/e\n\0"
    assert env["EXCLUDE_GENERATED"] == "1"
    assert env["GOPRIVATE"] == "go.example.com" and env["GOFLAGS"] == "-mod=mod"
    assert env["PATH"].startswith(str(tmp_path))
    assert "/usr/local/go/bin" in env["PATH"] and "/host/go/bin" in env["PATH"]
    assert "MODULES_FILE" not in w._harness_env(tmp_path, [], _Cfg())


def test_harness_env_carries_no_credential_into_module_downloads(monkeypatch, tmp_path):
    """`go mod download` runs the repository's module graph, so the entry's token
    never reaches it: no extraheader, nothing that names the token. Git still
    runs with the hardened settings (no system config, https and ssh only)."""
    monkeypatch.setattr(w.settings, "code_scip_go_bin_dir", str(tmp_path))
    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(tmp_path / "modcache"))
    private = _Cfg(github_token="ghp_secret", git_remote="https://github.com/acme/private.git")
    env = w._harness_env(tmp_path, ["svc"], private)
    assert "ghp_secret" not in " ".join(f"{k}={v}" for k, v in env.items())
    assert not any(v.startswith("AUTHORIZATION") for v in env.values())
    assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_TERMINAL_PROMPT"] == "0"


def test_each_entry_gets_its_own_module_cache(monkeypatch, tmp_path):
    """go reuses what is in GOMODCACHE without re-checking its sums, so a cache
    one repository's job can write must never be another's."""
    monkeypatch.setattr(w.settings, "code_scip_go_bin_dir", str(tmp_path))
    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(tmp_path / "modcache"))
    mine = w._harness_env(tmp_path, [], _Cfg(namespace="code-a"))
    theirs = w._harness_env(tmp_path, [], _Cfg(namespace="code-b"))
    assert mine["GOMODCACHE"] != theirs["GOMODCACHE"] and mine["GOPATH"] != theirs["GOPATH"]
    assert w._make_cache_dirs(_Cfg(namespace="code-a")) == [
        Path(mine["GOMODCACHE"]),
        Path(mine["GOPATH"]),
    ]
    assert Path(mine["GOMODCACHE"]).is_dir()
    assert Path(mine["GOMODCACHE"]).is_relative_to(tmp_path / "modcache")


def test_cache_entry_is_private_and_marked(monkeypatch, tmp_path):
    """The entry and its org directory are 0700, and the marker names the go tier, so
    the cache sweep removes the entry once no entry names it."""
    from server.code.app.index import tier_caches

    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(tmp_path / "modcache"))
    (tmp_path / "modcache").mkdir()
    (tmp_path / "modcache").chmod(0o755)
    w._make_cache_dirs(_Cfg())
    entry = tmp_path / "modcache" / "org" / "code-go"
    assert stat.S_IMODE(os.stat(entry).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(entry.parent).st_mode) == 0o700
    assert tier_caches.marker_tier(entry) == "go"
    assert stat.S_IMODE(os.stat(tmp_path / "modcache").st_mode) == 0o755  # the root's own


def test_unmarked_go_entry_adopted(monkeypatch, tmp_path):
    """An entry a Go pass made before entries were marked holds mod/ and no marker: it
    is marked and kept, its downloads with it."""
    from server.code.app.index import tier_caches

    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(tmp_path / "modcache"))
    entry = tmp_path / "modcache" / "org" / "code-go"
    (entry / "mod" / "cache").mkdir(parents=True)
    (entry / "mod" / "cache" / "x.zip").write_text("zip")
    w._make_cache_dirs(_Cfg())
    assert tier_caches.marker_tier(entry) == "go"
    assert (entry / "mod" / "cache" / "x.zip").read_text() == "zip"


def test_jvm_marked_go_entry_refused(monkeypatch, tmp_path):
    """An entry another tier marked is not the Go tier's: refused with kind permission,
    and nothing is written into it."""
    from server.code.app.index import tier_caches
    from server.code.app.index.tier_health import ToolOutputError

    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(tmp_path / "modcache"))
    entry = tmp_path / "modcache" / "org" / "code-go"
    entry.mkdir(parents=True)
    tier_caches.write_marker(entry, tier_caches.MARKER, "jvm", "another tier's cache")
    (entry / "m2").mkdir()
    with pytest.raises(ToolOutputError) as refused:
        w._make_cache_dirs(_Cfg())
    assert refused.value.kind == "permission"
    assert sorted(os.listdir(entry)) == [tier_caches.MARKER, "m2"]
    assert tier_caches.marker_tier(entry) == "jvm"


def test_planted_link_at_a_cache_dir_replaced(monkeypatch, tmp_path):
    """A link left at mod/ (an earlier build without the sandbox could plant one) is
    unlinked, never followed: GOMODCACHE is a real directory of the entry's own."""
    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(tmp_path / "modcache"))
    entry = tmp_path / "modcache" / "org" / "code-go"
    entry.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (entry / "mod").symlink_to(outside)
    modcache, gopath = w._make_cache_dirs(_Cfg())
    for d in (modcache, gopath):
        assert stat.S_ISDIR(os.lstat(d).st_mode) and stat.S_IMODE(os.lstat(d).st_mode) == 0o700
    assert os.listdir(modcache) == []
    assert os.listdir(outside) == ["keep.txt"]


@pytest.mark.asyncio
async def test_unsafe_cache_root_skips(monkeypatch, tmp_path: Path):
    """A module cache root tier_caches.unsafe_root refuses (here HOME) skips the entry
    with the reason, and nothing is written under it."""
    _host(monkeypatch, tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))  # Path.home() reads HOME
    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(home))
    p1, p2 = _patched(_repo("a" * 40, ""), [_Cfg()])
    with p1, p2, patch.object(w, "_run_harness", new=AsyncMock()) as harness:
        res = await w.run_pass()
    [skip] = res.skipped
    assert skip.startswith(f"code-go: code_scip_go_modcache {home}: ")
    assert "HOME" in skip
    harness.assert_not_awaited()
    assert list(home.iterdir()) == []


def test_registry_gives_the_go_worker_its_own_deadline(monkeypatch):
    """The Go compiler-tier pass runs under
    `code_scip_go_delta_timeout_seconds` plus headroom for the steps around the
    harness, not the 900 s the interval implies — a first pass over a few hundred
    modules can take longer and would be cancelled with nothing applied."""
    from server.settings import settings
    from server.workers import registry

    monkeypatch.setattr(settings, "code_scip_go_delta_enabled", True, raising=False)
    monkeypatch.setattr(settings, "code_scip_go_delta_timeout_seconds", 7200, raising=False)
    monkeypatch.setattr(settings, "code_scip_delta_enabled", False, raising=False)
    monkeypatch.setattr(settings, "code_scip_ts_delta_enabled", False, raising=False)
    spec = next(w for w in registry.enabled_workers() if w.name == "code_scip_go_delta")
    # the fetch and the forced checkout each run under `code_git_fetch_timeout_s`
    fetch_s = float(settings.code_git_fetch_timeout_s)
    assert spec.deadline_seconds() == 7200.0 + registry._TIER_HEADROOM_S + 2 * fetch_s
    assert spec.interval_seconds == settings.code_scip_go_delta_interval_seconds


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        "TierDegraded: svc: go mod download failed: x",
        "TierDegraded: svc: go mod download failed: dial tcp 1.2.3.4:443: connect: "
        "connection refused",
        # many modules: the stored error keeps only its end
        "TierDegraded: " + "; ".join(f"m{i}: go mod download failed: 404" for i in range(40)),
        "fatal: auth",
    ],
)
async def test_a_pass_that_builds_nothing_keeps_a_module_failure_and_clears_any_other(
    error: str,
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    state = {
        "git_head": "b" * 40,
        "scip_commit_go": "b" * 40,  # current: nothing to build
        "tier_health:go": tier_health.failed(None, "go", error, t0).to_json(),
    }
    repo = _stateful_repo(state)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        await w.run_pass()
    still = tier_health.parse("go", state["tier_health:go"]).failing
    assert still is ("go mod download failed" in error)


@pytest.mark.asyncio
async def test_a_harness_that_failed_outright_is_a_harness_failure_not_a_module(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    async def failed(*_: Any, **__: Any) -> tuple[int, str, Unmasked]:
        out = "skip a: go mod download failed: 404\ndone b\nconvert_delta: panic: boom\n"
        return 123, out, Unmasked(out.encode())

    monkeypatch.setattr(w, "_harness_env", lambda *_: {})
    monkeypatch.setattr(w, "_make_cache_dirs", lambda *_: [])
    monkeypatch.setattr(w, "_bin_dirs", lambda: [])
    monkeypatch.setattr(w, "run_harness", failed)
    with pytest.raises(RuntimeError) as err:
        await w._run_harness(tmp_path, "a" * 40, "b" * 40, tmp_path, [], _Cfg())
    text = f"RuntimeError: {err.value}"
    assert "go mod download failed" not in text
    assert tier_health.classify(text) == "harness"


_PRIVATE = (
    "skip svc: go mod download failed: If this is a private repository, see "
    "https://go.dev/doc/faq#git_https for additional information."
)


def _stateful_repo(state: dict[str, str], details: dict[str, str] | None = None) -> AsyncMock:
    repo = AsyncMock()
    repo.details = {} if details is None else details
    repo.stamps = {}  # each key's `updated_at`; None until a write stamps it

    async def get_state(org, ns, key):
        return state.get(key, "")

    async def get_state_entry(org, ns, key):
        if key not in state:
            return None
        return {
            "value": state[key],
            "detail": repo.details.get(key, ""),
            "updated_at": repo.stamps.get(key),
        }

    async def set_state(org, ns, key, value, detail="", updated_at=None, past=None):
        state[key] = value
        repo.details[key] = detail
        repo.stamps[key] = updated_at
        writes.append(key)

    writes: list[str] = []
    repo.get_state.side_effect = get_state
    repo.get_state_entry.side_effect = get_state_entry
    repo.set_state.side_effect = set_state
    repo.writes = writes
    return repo


def _behind(repo: AsyncMock, *keys: str) -> None:
    """`repo`'s state read on a replica behind the writes of `keys`: a read of one with
    sequential consistency finds the row as it stands, and any other finds none."""
    from server.core.ch import sequential_reads_active

    read, read_entry = repo.get_state.side_effect, repo.get_state_entry.side_effect

    async def get_state(org, ns, key):
        return "" if key in keys and not sequential_reads_active() else await read(org, ns, key)

    async def get_state_entry(org, ns, key):
        if key in keys and not sequential_reads_active():
            return None
        return await read_entry(org, ns, key)

    repo.get_state.side_effect = get_state
    repo.get_state_entry.side_effect = get_state_entry


async def _one_pass(monkeypatch, tmp_path: Path, state: dict[str, str], log: str) -> Any:
    _host(monkeypatch, Path(tempfile.mkdtemp(dir=tmp_path)))  # each pass its own host dirs

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        return _built(out_dir, head, modules, log)

    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["svc"]))
    repo = _stateful_repo(state)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    return res, repo


@pytest.mark.asyncio
async def test_a_module_whose_dependency_cannot_be_fetched_is_recorded_once_not_failing(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": ""}
    res, repo = await _one_pass(monkeypatch, tmp_path, state, f"{_PRIVATE}\n")
    record = tier_health.parse("go", state["tier_health:go"])
    assert record is not None and record.state == "unavailable" and not record.failing
    assert record.kind == "dependency_unavailable" and "LOOM_CODE_SCIP_GO_PRIVATE" in record.fix
    assert not res.errors
    # the same again: nothing more is written (shown once), and it never counts passes
    state["scip_commit_go"] = ""
    _, repo = await _one_pass(monkeypatch, tmp_path, state, f"{_PRIVATE}\n")
    assert "tier_health:go" not in repo.writes
    assert tier_health.parse("go", state["tier_health:go"]).failed_passes == 0


@pytest.mark.asyncio
async def test_an_unavailable_dependency_is_kept_by_a_pass_that_builds_nothing_and_cleared_by_one_that_builds(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    note = tier_health.unavailable(None, "go", _PRIVATE, t0).to_json()
    state = {"git_head": "b" * 40, "scip_commit_go": "b" * 40, "tier_health:go": note}
    repo = _stateful_repo(state)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        await w.run_pass()  # current: nothing to build
    assert state["tier_health:go"] == note
    state["scip_commit_go"] = ""
    await _one_pass(monkeypatch, tmp_path, state, "done svc\n")
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"


@pytest.mark.asyncio
async def test_a_module_that_fails_for_another_reason_still_fails_the_tier(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": ""}
    log = f"{_PRIVATE}\nskip lib: go mod download failed: no matching versions\n"
    await _one_pass(monkeypatch, tmp_path, state, log)
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.failing and record.kind == "module" and "lib" in record.error
    assert "svc" in record.error  # the unreachable one is named too


@pytest.mark.asyncio
async def test_the_entry_lock_path_notes_a_dependency_it_cannot_fetch(monkeypatch) -> None:
    from server.cli import code_scip
    from server.code.domain.index import tier_health

    state: dict[str, str] = {}
    repo = _stateful_repo(state)
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda ch=None: repo)
    await code_scip._record_tier("org", "code-go", "go", 0, f"{_PRIVATE}\ndone lib\n".encode())
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.state == "unavailable" and not record.failing
    # a later clean exit clears it
    await code_scip._record_tier("org", "code-go", "go", 0, b"done lib\n")
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"


@pytest.mark.asyncio
async def test_the_same_unreachable_modules_in_any_order_are_noted_once(
    monkeypatch, tmp_path: Path
) -> None:
    other = "skip lib: go mod download failed: If this is a private repository, see x"
    state = {"git_head": "b" * 40, "scip_commit_go": ""}
    await _one_pass(monkeypatch, tmp_path, state, f"{_PRIVATE}\n{other}\n")
    state["scip_commit_go"] = ""
    _, repo = await _one_pass(monkeypatch, tmp_path, state, f"{other}\n{_PRIVATE}\n")
    assert "tier_health:go" not in repo.writes


@pytest.mark.asyncio
async def test_a_window_with_no_go_change_keeps_the_note(monkeypatch, tmp_path: Path) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    note = tier_health.unavailable(None, "go", _PRIVATE.removeprefix("skip "), t0).to_json()
    state = {"git_head": "c" * 40, "scip_commit_go": "b" * 40, "tier_health:go": note}
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["README.md"]))
    monkeypatch.setattr(w, "modules_for_window", lambda changed, dirs, workspaces=(): [])
    await _one_pass(monkeypatch, tmp_path, state, "")
    assert state["tier_health:go"] == note and state["scip_commit_go"] == "c" * 40


def test_harness_env_passes_only_the_named_variables(monkeypatch, tmp_path):
    monkeypatch.setattr(w.settings, "code_scip_go_bin_dir", str(tmp_path))
    monkeypatch.setattr(w.settings, "code_scip_go_modcache", str(tmp_path / "modcache"))
    monkeypatch.setenv("GOPROXY_TOKEN", "t0k")
    monkeypatch.setenv("OTHER_TOKEN", "nope")
    monkeypatch.setattr(w.settings, "code_tier_env_passthrough", "GOPROXY_TOKEN")
    env = w._harness_env(tmp_path, [], _Cfg())
    assert env["GOPROXY_TOKEN"] == "t0k" and "OTHER_TOKEN" not in env
    assert "GOPROXY_TOKEN" not in w._harness_env(tmp_path, [], _Cfg(source="registry"))


async def _passes(
    monkeypatch, tmp_path: Path, state: dict[str, str], logs: list[str], changed: list[str]
) -> list[tuple[str, str, list[str]]]:
    """One pass per log in `logs`, over the modules `lib` and `svc`; the harness calls."""
    calls: list[tuple[str, str, list[str]]] = []
    for log in logs:
        _host(monkeypatch, Path(tempfile.mkdtemp(dir=tmp_path)))

        async def fake_harness(co, base, head, out_dir, modules, cfg, log=log):
            calls.append((base, head, modules))
            return _built(out_dir, head, modules, log)

        monkeypatch.setattr(w, "git", AsyncMock())
        monkeypatch.setattr(w, "_run_harness", fake_harness)
        monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
        monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=changed))
        p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
        with p1, p2:
            res = await w.run_pass()
        assert not res.errors, res.errors
    return calls


@pytest.mark.asyncio
async def test_a_module_that_failed_runs_again_at_the_same_commit_and_clears_the_record(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": ""}
    # the module fails once (say, a cache the toolchain could not write), then builds
    logs = ["done lib\nskip svc: scip-go failed: \n", "done svc\n"]
    calls = await _passes(monkeypatch, tmp_path, state, logs[:1], [])
    assert tier_health.parse("go", state["tier_health:go"]).failing
    # no new commit: the next pass runs the failed module alone, in full
    calls = await _passes(monkeypatch, tmp_path, state, logs[1:], [])
    assert calls == [("--full", "b" * 40, ["svc"])]
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"
    assert state["scip_commit_go_retry"] == "" and state["scip_commit_go"] == "b" * 40


@pytest.mark.asyncio
async def test_a_module_that_failed_in_a_window_runs_again_from_that_windows_base(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": "a" * 40}
    calls = await _passes(
        monkeypatch, tmp_path, state, ["skip svc: scip-go failed: x\n"], ["svc/a.go"]
    )
    assert calls == [("a" * 40, "b" * 40, ["svc"])]
    assert json.loads(state["scip_commit_go_retry"]) == {"svc": "a" * 40}
    # the branch moves, touching only `lib`: `svc` still runs from `a`, `lib` from `b`
    state["git_head"] = "c" * 40
    calls = await _passes(monkeypatch, tmp_path, state, ["done lib\ndone svc\n"], ["lib/a.go"])
    assert calls == [("a" * 40, "c" * 40, ["svc"]), ("b" * 40, "c" * 40, ["lib"])]
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"
    assert state["scip_commit_go_retry"] == "" and state["scip_commit_go"] == "c" * 40


@pytest.mark.asyncio
async def test_a_module_failure_recorded_without_its_modules_runs_every_module_again(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: svc: scip-go failed:", t0)
    state = {"git_head": "b" * 40, "scip_commit_go": "b" * 40, "tier_health:go": record.to_json()}
    calls = await _passes(monkeypatch, tmp_path, state, ["done lib\ndone svc\n"], [])
    assert calls == [("--full", "b" * 40, [])]
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"


@pytest.mark.asyncio
async def test_a_module_failure_recorded_without_its_modules_runs_every_module_on_a_moved_branch(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: svc: scip-go failed:", t0)
    state = {"git_head": "c" * 40, "scip_commit_go": "b" * 40, "tier_health:go": record.to_json()}
    calls = await _passes(monkeypatch, tmp_path, state, ["done lib\ndone svc\n"], ["lib/a.go"])
    assert calls == [("--full", "c" * 40, [])]
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"


@pytest.mark.asyncio
async def test_a_full_run_for_an_unnamed_module_failure_that_times_out_runs_again(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: svc: scip-go failed:", t0)
    state = {"git_head": "b" * 40, "scip_commit_go": "b" * 40, "tier_health:go": record.to_json()}
    calls: list[tuple[str, str, list[str]]] = []
    logs: list[str | BaseException] = [TimeoutError("harness timed out"), "done lib\ndone svc\n"]

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        log = logs.pop(0)
        if isinstance(log, BaseException):
            raise log
        return _built(out_dir, head, modules, log)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        res = await w.run_pass()  # the full run stops before it names a module
    assert res.errors and tier_health.parse("go", state["tier_health:go"]).failing
    with p1, p2:
        res = await w.run_pass()  # the next pass owes the same full run
    assert not res.errors, res.errors
    assert calls == [("--full", "b" * 40, []), ("--full", "b" * 40, [])]
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"
    assert state["scip_commit_go"] == "b" * 40


@pytest.mark.asyncio
async def test_a_module_whose_dependency_cannot_be_fetched_is_not_retried_every_pass(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": "a" * 40}
    calls = await _passes(monkeypatch, tmp_path, state, [f"{_PRIVATE}\n"], ["svc/a.go"])
    assert calls == [("a" * 40, "b" * 40, ["svc"])]
    assert tier_health.parse("go", state["tier_health:go"]).state == "unavailable"
    assert not state.get("scip_commit_go_retry")
    # the branch has not moved, so the module does not run again
    assert await _passes(monkeypatch, tmp_path, state, [f"{_PRIVATE}\n"], []) == []


@pytest.mark.asyncio
async def test_an_unavailable_note_at_the_current_commit_does_not_run_every_module(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    note = tier_health.unavailable(None, "go", _PRIVATE.removeprefix("skip "), t0).to_json()
    state = {"git_head": "b" * 40, "scip_commit_go": "b" * 40, "tier_health:go": note}
    assert await _passes(monkeypatch, tmp_path, state, ["done lib\n"], []) == []
    assert state["tier_health:go"] == note


@pytest.mark.asyncio
async def test_a_module_that_cannot_be_fetched_runs_again_with_a_module_that_failed_beside_it(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": "a" * 40}
    calls: list[tuple[str, str, list[str]]] = []
    logs = {"lib": "skip lib: scip-go failed: x\n", "svc": f"{_PRIVATE}\n"}

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        return _built(out_dir, head, modules, "".join(logs[m] for m in modules))

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go", "svc/a.go"]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        await w.run_pass()  # `lib` will not build, `svc` cannot fetch a dependency
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.failing and "lib" in record.error and "svc" in record.error
    # no new commit, and `lib` builds now: `svc` runs again beside it and keeps its note
    logs["lib"] = "done lib\n"
    with p1, p2:
        await w.run_pass()
    assert calls[1:] == [("a" * 40, "b" * 40, ["lib", "svc"])]
    assert tier_health.parse("go", state["tier_health:go"]).state == "unavailable"
    assert state["scip_commit_go_retry"] == "" and state["scip_commit_go"] == "b" * 40
    with p1, p2:
        await w.run_pass()  # the note alone is not retried
    assert len(calls) == 2


async def _marking_pass(
    monkeypatch,
    tmp_path: Path,
    state: dict[str, str],
    svc: str,
    rows: set[str],
    changed: list[str] | None = None,
    dirs: AsyncMock | None = None,
) -> tuple[AsyncMock, list[str]]:
    """One pass over `lib`, `svc` and `svc/sub` that changed `changed` (default
    `_CHANGED`), the tier holding compiler rows for `rows`, which only a read with
    sequential consistency sees (`rows_behind_replica`), and its marks in `state`; `svc`
    builds (`ok`), has no Go change in its window (`unchanged`), fails (`broken`), cannot
    fetch a dependency (`unavailable`) or is a retry from `a` whose run is held (`held`).
    `dirs` lists the modules (default: those three). The repository, and the state keys
    and marks in the order written."""
    from server.code.app.index import scip_delta

    logs = {
        "ok": "done svc\n",
        "unchanged": "skip svc (no Go change in window)\n",
        "broken": "skip svc: scip-go failed: x\n",
        "unavailable": _PRIVATE + "\n",
    }

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        ran = modules or ["lib", "svc", "svc/sub"]  # a full run: every module
        log = "".join(logs[svc] if m == "svc" else f"done {m}\n" for m in ran)
        return _built(out_dir, head, modules, log)

    async def held(repo, cfg, watermark, base, target, result, shape):
        return svc == "held" and base == "a" * 40

    async def tracked(co, modules):
        return [p for p in _TRACKED if any(p.startswith(f"{m}/") for m in modules)]

    async def marks(org, ns, tier, *, value="", value_prefix=""):
        from server.core.ch import sequential_reads_active

        repo.consistent.append(sequential_reads_active())  # read after this pass's writes
        prefix = f"scip_stale:{tier}:"
        return {
            k.removeprefix(prefix)
            for k, v in state.items()
            if k.startswith(prefix)
            and v
            and (not value or v == value)
            and v.startswith(value_prefix)
        }

    async def revision_marks(org, ns, tier):
        prefix = f"scip_stale:{tier}:"
        return {
            k.removeprefix(prefix): v.removeprefix("revision:")
            for k, v in state.items()
            if k.startswith(prefix) and v.startswith("revision:")
        }

    async def set_states(org, ns, values):
        state.update(values)
        repo.writes.extend(values)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(
        scip_delta, "apply_delta", AsyncMock(return_value=scip_delta.ScipApplyStats())
    )
    monkeypatch.setattr(w, "refusal_held", held)
    monkeypatch.setattr(w, "_module_dirs", dirs or AsyncMock(return_value=_MODULES))
    window = _CHANGED if changed is None else changed
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=window))
    monkeypatch.setattr(w, "_tracked_files", tracked)
    repo = _stateful_repo(state)
    repo.consistent = []
    rows_behind_replica(repo, rows)
    repo.scip_stale_marks.side_effect = marks
    repo.scip_revision_marks.side_effect = revision_marks
    repo.set_states.side_effect = set_states
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        await w.run_pass()
    return repo, repo.writes


_MODULES = ["lib", "svc", "svc/sub"]
_CHANGED = ["lib/a.go", "svc/old.go", "svc/new.go", "svc/go.sum", "svc/sub/x.go", "src/a.cpp"]
# the files the checkout tracks at the target
_TRACKED = ["lib/a.go", "svc/README.md", "svc/kept.go", "svc/new.go", "svc/old.go", "svc/sub/x.go"]


def _marks(state: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in state.items() if k.startswith("scip_stale:")}


@pytest.mark.asyncio
@pytest.mark.parametrize("svc", ["broken", "unavailable", "held"])
@pytest.mark.parametrize(
    "module_file",
    [
        *("", "svc/go.sum", "svc/go.mod", "svc/pkg/go.sum"),
        *("go.work", "svc/go.work.sum", "lib/go.work", "svc/sub/go.work"),
    ],
    ids=str,
)
async def test_a_module_the_pass_did_not_build_keeps_its_changed_files_stale(
    monkeypatch, tmp_path: Path, svc: str, module_file: str
) -> None:
    """The watermark moves past `svc`'s changes without its delta: each changed Go file
    of `svc` with compiler rows is marked stale with its run's base, before the watermark
    is written. `svc/new.go` has no rows (no edge to read as current), `svc/kept.go`
    did not change, `svc/sub` is its own module, and the modules that built mark nothing.
    A change to `svc`'s own `go.mod` or `go.sum`, or to a `go.work` or `go.work.sum` in
    its directory or above it, can move any edge of it, so then every file of `svc` with
    rows is marked; a `go.sum` Go does not read is not `svc`'s own, and a workspace of
    another directory or of one below `svc` is not `svc`'s."""
    state = {"git_head": "c" * 40, "scip_commit_go": "b" * 40}
    if svc == "held":
        state["scip_commit_go_retry"] = json.dumps({"svc": "a" * 40})
    rows = {"lib/a.go", "svc/old.go", "svc/kept.go", "svc/sub/x.go", "src/a.cpp"}
    changed = [p for p in _CHANGED if p != "svc/go.sum"] + ([module_file] if module_file else [])
    repo, writes = await _marking_pass(monkeypatch, tmp_path, state, svc, rows, changed)
    assert repo.consistent and all(repo.consistent)
    base = "a" * 40 if svc == "held" else "b" * 40
    whole = ("svc/go.sum", "svc/go.mod", "go.work", "svc/go.work.sum")
    marked = ["svc/old.go", "svc/kept.go"] if module_file in whole else ["svc/old.go"]
    assert _marks(state) == {f"scip_stale:go:{p}": f"unbuilt:{base}" for p in marked}
    assert writes.index("scip_stale:go:svc/old.go") < writes.index("scip_commit_go")
    assert state["scip_commit_go"] == "c" * 40


@pytest.mark.asyncio
async def test_a_module_a_full_run_did_not_build_keeps_every_file_with_rows_stale(
    monkeypatch, tmp_path: Path
) -> None:
    state = {"git_head": "c" * 40, "scip_commit_go": ""}
    rows = {"lib/a.go", "svc/old.go", "svc/kept.go", "svc/sub/x.go", "src/a.cpp", "svc/README.md"}
    await _marking_pass(monkeypatch, tmp_path, state, "broken", rows)
    marks = dict.fromkeys(["scip_stale:go:svc/kept.go", "scip_stale:go:svc/old.go"], "unbuilt:")
    assert _marks(state) == marks


@pytest.mark.asyncio
async def test_a_mark_in_force_stands_when_its_module_does_not_build(
    monkeypatch, tmp_path: Path
) -> None:
    """A file already marked (here a skipped document) keeps its mark: an unbuilt mark
    in its place would end with the module's next build from that base, before any delta
    applies the file."""
    state = {"git_head": "c" * 40, "scip_commit_go": "b" * 40, "scip_stale:go:svc/old.go": "1" * 40}
    await _marking_pass(monkeypatch, tmp_path, state, "broken", {"svc/old.go", "svc/new.go"})
    assert _marks(state) == {
        "scip_stale:go:svc/old.go": "1" * 40,
        "scip_stale:go:svc/new.go": f"unbuilt:{'b' * 40}",
    }


@pytest.mark.asyncio
async def test_a_build_s_mark_for_a_row_it_did_not_compile_gives_way_when_its_module_does_not_build(
    monkeypatch, tmp_path: Path
) -> None:
    """`svc/old.go` holds the mark of build `b` for a row it did not compile, and the window
    reverts the file to `b`'s bytes and changes `svc/go.mod`, whose build fails. The move
    ends that mark, as the row holds the build's bytes again (`end_tied_marks`, run by
    `mark_uncovered`), while `svc`'s rows still miss the `go.mod` change: the unbuilt mark
    takes its place, and stands until a build of `svc` covers the file."""
    from server.code.app.index import scip_delta

    base = "b" * 40
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": base,
        "scip_stale:go:svc/old.go": f"revision:{base}",
    }

    async def reverted(repo, org, ns, tier, commit, *, until, held_to=None):
        state.update({k: "" for k, v in state.items() if v.startswith("revision:")})

    monkeypatch.setattr(scip_delta, "mark_uncovered", reverted)
    changed = [p for p in _CHANGED if p != "svc/old.go"] + ["svc/go.mod"]
    rows = {"svc/old.go", "svc/kept.go"}
    await _marking_pass(monkeypatch, tmp_path, state, "broken", rows, changed)
    assert _marks(state) == {f"scip_stale:go:{p}": f"unbuilt:{base}" for p in sorted(rows)}
    assert state["scip_commit_go"] == "c" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize("tied", [True, False], ids=["row tied", "row untied"])
async def test_a_retry_that_builds_its_module_marks_a_file_whose_row_the_target_lacks(
    monkeypatch, tmp_path: Path, tied: bool
) -> None:
    """`svc` runs again from `a` and builds without applying `svc/old.go`. Its unbuilt mark
    may stand where a build's mark for a row it did not compile was: it ends when the file's
    row holds the bytes the target compiled (`uncovered_of`), and becomes the target's mark
    for that row otherwise."""
    from server.code.app.index import scip_delta

    target = "c" * 40
    state = {
        "git_head": target,
        "scip_commit_go": target,
        "scip_commit_go_retry": json.dumps({"svc": "a" * 40}),
        "scip_stale:go:svc/old.go": f"unbuilt:{'a' * 40}",
    }
    asked: list[tuple[str, list[str]]] = []

    async def uncovered(repo, org, ns, commit, paths, *, held_to=None):
        asked.append((commit, sorted(paths)))
        return set() if tied else set(paths)

    monkeypatch.setattr(scip_delta, "uncovered_of", uncovered)
    await _marking_pass(monkeypatch, tmp_path, state, "ok", {"svc/old.go"})
    assert asked == [(target, ["svc/old.go"])]
    assert state["scip_stale:go:svc/old.go"] == ("" if tied else f"revision:{target}")


@pytest.mark.asyncio
async def test_the_module_listing_leaves_out_a_directory_that_is_not_utf8(tmp_path: Path):
    """The harness's own listing drops a module whose directory is not UTF-8, and no tier
    holds rows under it. Read with a replacement character, it was a module a window named:
    the harness could not enter the directory so spelled and failed on every pass. A name
    that holds U+FFFD itself is UTF-8, and a module like any other. Each `go.mod` is staged
    in the index alone, with no file on disk: a filesystem may refuse a name that is not
    UTF-8 (APFS does)."""

    def git(*args: bytes, stdin: bytes | None = None) -> bytes:
        argv = [b"git", b"-C", os.fsencode(tmp_path), *args]
        return subprocess.run(argv, input=stdin, check=True, capture_output=True).stdout

    git(b"init", b"-q")
    blob = git(b"hash-object", b"-w", b"--stdin", stdin=b"module example.com/m\n").strip()
    for raw in (b"svc", "svc/caf\u00e9".encode(), "svc/m\ufffd".encode(), b"svc/n\xff"):
        entry = b"100644," + blob + b"," + raw + b"/go.mod"
        git(b"update-index", b"--add", b"--cacheinfo", entry)
    assert await w._module_dirs(tmp_path) == ["svc", "svc/caf\u00e9", "svc/m\ufffd"]


@pytest.mark.asyncio
async def test_a_module_listing_git_fails_raises(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="git ls-files exit"):
        await w._module_dirs(tmp_path / "missing")  # git cannot change to it: exit 128


@pytest.mark.asyncio
async def test_a_module_listing_that_fails_keeps_the_watermark(monkeypatch, tmp_path: Path) -> None:
    """The pass lists the checkout's modules once, and its window's modules, its runs and
    the marks of a module that did not build (`_mark_unbuilt`) all read that listing. A
    listing git fails raises: read as no module, it would place no changed file in one, so
    the pass would mark none of `svc`'s and move past them. The watermark and the marks
    stay as they were."""
    state = {"git_head": "c" * 40, "scip_commit_go": "b" * 40}
    listing = w._module_dirs
    gone = tmp_path / "missing"  # git cannot change to it: exit 128

    async def module_dirs(checkout: Path) -> list[str]:
        return await listing(gone)

    dirs = AsyncMock(side_effect=module_dirs)
    await _marking_pass(monkeypatch, tmp_path, state, "broken", {"svc/old.go"}, dirs=dirs)
    assert dirs.await_count == 1
    assert state["scip_commit_go"] == "b" * 40
    assert not _marks(state)


@pytest.mark.asyncio
@pytest.mark.parametrize(("svc", "windows"), [("broken", 1), ("held", 2)])
async def test_a_pass_reads_its_module_listing_once_and_each_base_s_window_once(
    monkeypatch, tmp_path: Path, svc: str, windows: int
) -> None:
    """`lib` and `svc/sub` build and `svc` does not: the run's apply, the end of the unbuilt
    marks and `_mark_unbuilt` read the listing the pass took and the paths the window
    answers for as the pass first read them (`_answers_of`), so git lists the modules
    once and diffs each base once: the window's, and a held retry's own base."""
    state = {"git_head": "c" * 40, "scip_commit_go": "b" * 40}
    if svc == "held":
        state["scip_commit_go_retry"] = json.dumps({"svc": "a" * 40})
    rows = {"lib/a.go", "svc/old.go", "svc/sub/x.go"}
    await _marking_pass(monkeypatch, tmp_path, state, svc, rows)
    assert w._module_dirs.await_count == 1
    assert w._changed_paths.await_count == windows
    base = "a" * 40 if svc == "held" else "b" * 40
    assert state["scip_stale:go:svc/old.go"] == f"unbuilt:{base}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("svc", "base"),
    [("ok", "a" * 40), ("unchanged", "a" * 40), ("ok", "")],
    ids=["builds", "no Go change", "full run builds"],
)
async def test_a_retry_that_builds_its_module_ends_the_marks_of_its_base(
    monkeypatch, tmp_path: Path, svc: str, base: str
) -> None:
    """`svc` runs again from `base` and builds, or finds no Go change (its window reverted
    the change it failed on): the marks of `svc`'s files written from `base` end, whether
    or not its delta named them. A full run that did not build `svc` retries it from `""`,
    with the marks it wrote from there. A mark from another base, of another module, or
    of a skipped document stands."""
    stands = {
        "scip_stale:go:svc/gone.go": f"unbuilt:{'b' * 40}",
        "scip_stale:go:svc/sub/x.go": f"unbuilt:{base}",
        "scip_stale:go:svc/skip.go": "1" * 40,
    }
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "c" * 40,
        "scip_commit_go_retry": json.dumps({"svc": base}),
        "scip_stale:go:svc/old.go": f"unbuilt:{base}",
        **stands,
    }
    repo, _ = await _marking_pass(monkeypatch, tmp_path, state, svc, {"svc/old.go"})
    assert repo.consistent and all(repo.consistent)
    assert _marks(state) == {"scip_stale:go:svc/old.go": "", **stands}
    assert state["scip_commit_go_retry"] == ""


@pytest.mark.asyncio
async def test_a_retry_whose_build_fails_again_keeps_the_marks_of_its_base(
    monkeypatch, tmp_path: Path
) -> None:
    """A retry whose window reverted its Go changes but kept a changed `go.mod` or
    `go.sum` builds the module (`run_go_monorepo_delta.sh`), so its build can fail again:
    the marks it wrote from its base stand, and the module stays owed from that base."""
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "c" * 40,
        "scip_commit_go_retry": json.dumps({"svc": "a" * 40}),
        "scip_stale:go:svc/old.go": f"unbuilt:{'a' * 40}",
    }
    await _marking_pass(monkeypatch, tmp_path, state, "broken", {"svc/old.go"})
    assert _marks(state) == {"scip_stale:go:svc/old.go": f"unbuilt:{'a' * 40}"}
    assert json.loads(state["scip_commit_go_retry"]) == {"svc": "a" * 40}


async def _retiring_pass(
    monkeypatch,
    tmp_path: Path,
    state: dict[str, str],
    *,
    dirs: list[str],
    changed: list[str],
    tracked: list[str],
    rows: set[str],
    outputs: dict[str, Any],
    gone_at_target: frozenset[str] = frozenset(),
    clone_holds_target: bool = True,
    edges_only: frozenset[str] = frozenset(),
    changed_from: dict[str, list[str]] | None = None,
    at_target: tuple[str, ...] = (),
    links: dict[str, str] | None = None,
    stops: bool = False,
    stop: str = "",
) -> tuple[
    AsyncMock, list[tuple[str, list[str], list[str], list[str]]], list[tuple[str, list[str]]]
]:
    """One pass over the target's modules `dirs` ('' for the root) whose window changed
    `changed` (a window from a base `changed_from` names, what it names), the checkout
    tracking `tracked`, the target's tree holding every file but
    `gone_at_target` (in a bare clone that holds the target unless `clone_holds_target`
    is false) and the tier holding compiler rows for `rows`, which only a read with
    sequential consistency sees (`rows_behind_replica`), of them edges alone for
    `edges_only` (which the symbols' own read, `live_scip_paths`, lacks), its marks in
    `state`, the checkout holding the files `at_target` names, and tracking its `go.work`
    files among them (`_workspace_dirs`), and the links `links` names, by path and
    target.
    The harness writes each module's output as `outputs` names it, under (base, module)
    for a run from that base ("--full" for a full run) or else under the module: a delta (`files`,
    `skipped`, `deleted`; an unnamed module's holds nothing), `"skip"` for nothing to
    build, or `"broken"` for a failed build. Each apply is recorded as (commit, the
    documents its delta holds, the paths it deletes, the ones it skips), in the repository's
    writes as `apply:` and the deleted paths, and as `apply_delta` does it empties the
    marks of the paths it applies or deletes, and the rows of those it deletes, and marks
    each skipped one at its commit. The pass ends with no error, or with one where `stops`
    (a stop the test patched in) or where it stops at `stop` (`_stop_a_pass`). The
    repository, the applies, and the harness calls (base, modules)."""
    from server.code.app.index import gitrepo, scip_delta

    applies: list[tuple[str, list[str], list[str], list[str]]] = []
    calls: list[tuple[str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, list(modules)))
        log = []
        for m in modules or [d or "." for d in dirs]:
            name = "" if m == "." else urllib.parse.quote(m, safe="")
            out = outputs.get((base, m), outputs.get(m, {}))
            if out == "skip":
                (out_dir / f"{name}.skip").touch()
                log.append(f"skip {m} (0 go files)")
            elif out == "broken":
                log.append(f"skip {m}: scip-go failed: x")
            else:
                files = [{"path": p, "symbols": [], "edges": []} for p in out.get("files", [])]
                delta = {
                    "delta_version": 2,
                    "commit": head,
                    "files": files,
                    "deleted_files": out.get("deleted", []),
                    "skipped_files": out.get("skipped", []),
                }
                (out_dir / f"{name}.json").write_text(json.dumps(delta))
                log.append(f"done {m}")
        return Unmasked("".join(f"{line}\n" for line in log).encode())

    async def apply(repo_, org, ns, delta, *, tier):
        assert tier == "go"
        held = getattr(delta, "paths", None)  # a delta file's documents, [] where it only deletes
        if held is None:
            held = [f.path for f in delta.files]
        deleted, skipped = sorted(delta.deleted_files), sorted(delta.skipped_files)
        applies.append((delta.commit, sorted(held), deleted, skipped))
        repo.writes.append("apply:" + ",".join(deleted))
        rows.difference_update(deleted)
        for p in [*held, *deleted]:
            if state.get(f"scip_stale:go:{p}"):
                state[f"scip_stale:go:{p}"] = ""
        state.update({f"scip_stale:go:{p}": delta.commit for p in skipped})
        return scip_delta.ScipApplyStats()

    async def marks(org, ns, tier, *, value="", value_prefix="", **_):
        prefix = f"scip_stale:{tier}:"
        return {
            k.removeprefix(prefix)
            for k, v in state.items()
            if k.startswith(prefix)
            and v
            and (not value or v == value)
            and v.startswith(value_prefix)
        }

    async def set_states(org, ns, values):
        state.update(values)
        repo.writes.extend(values)

    async def listed(co, modules):
        return [p for p in tracked if any(m == "." or p.startswith(f"{m}/") for m in modules)]

    async def blobs(git_dir, sha, paths):
        assert sha == state["git_head"]
        return {p for p in paths if p not in gone_at_target}

    async def holds(git_dir, sha):
        return clone_holds_target and sha == state["git_head"]

    _host(monkeypatch, tmp_path)

    async def checked_out(cwd: Path, *args: str, **kw: Any) -> None:
        if args[:1] == ("checkout",):  # the files of the checkout at the target a test reads
            for path in at_target:
                (cwd / path).parent.mkdir(parents=True, exist_ok=True)
                (cwd / path).write_text("")
            for path, target in (links or {}).items():
                (cwd / path).parent.mkdir(parents=True, exist_ok=True)
                (cwd / path).symlink_to(target)

    monkeypatch.setattr(w, "git", checked_out)
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(scip_delta, "apply_delta", apply)
    monkeypatch.setattr(scip_delta, "uncovered_of", AsyncMock(return_value=set()))
    monkeypatch.setattr(gitrepo, "blob_paths_at", blobs)
    monkeypatch.setattr(gitrepo, "has_commit", holds)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=dirs))
    works = sorted(
        {d for d, _, name in (p.rpartition("/") for p in at_target) if name == "go.work"}
    )
    monkeypatch.setattr(w, "_workspace_dirs", AsyncMock(return_value=works))

    async def window(repo_dir, base, head, *, deleted_only=False):
        return (changed_from or {}).get(base, changed)

    monkeypatch.setattr(w, "_changed_paths", AsyncMock(side_effect=window))
    monkeypatch.setattr(w, "_tracked_files", listed)
    repo = _stateful_repo(state)
    rows_behind_replica(repo, rows, edges_only)
    repo.scip_stale_marks.side_effect = marks
    repo.scip_revision_marks.return_value = {}
    repo.set_states.side_effect = set_states
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2, monkeypatch.context() as stopped:
        if stop:
            _stop_a_pass(stopped, repo, stop)
        res = await w.run_pass()
    assert bool(res.errors) is (stops or bool(stop)), res.errors
    return repo, applies, calls


@pytest.mark.asyncio
@pytest.mark.parametrize("run", ["window", "retry"])
async def test_a_changed_file_a_built_module_leaves_out_stays_marked_until_a_delta_applies_it(
    monkeypatch, tmp_path: Path, run: str
) -> None:
    """A build constraint now excludes `svc/x.go` from this host's build: `svc` builds and
    its delta holds no document for it, and Git deletes nothing. Its compiler rows describe
    the file as an earlier build compiled it, which another producer's, with its own
    platform or tags, may still compile: `svc`'s delta lists it as a skipped document, so
    its rows stay, marked at the target until a delta applies the file. In a retry that
    mark takes the place of the unbuilt one the module's failure left, which the build
    would end while the old edges read as current. The rows are read as the newest any
    replica holds (`scip_rowed_paths`, here over `rows_behind_replica`): one behind their
    write hides `svc/x.go`, so the delta would not list it, and the retry would end its
    unbuilt mark under the move. A document the delta holds, skips or deletes keeps its
    own way; the vendor file the window changed holds no row and gets no mark; a file of
    the nested module `svc/sub` or of a module this run did not build is not `svc`'s."""
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    state = {"git_head": c, "scip_commit_go": b}
    if run == "retry":
        state |= {
            "scip_commit_go": c,
            "scip_commit_go_retry": json.dumps({"svc": a}),
            "scip_stale:go:svc/x.go": f"unbuilt:{a}",
        }
    svc = {"files": ["svc/kept.go"], "skipped": ["svc/skip.go"], "deleted": ["svc/gone.go"]}
    changed = [
        *("svc/x.go", "svc/kept.go", "svc/skip.go", "svc/gone.go", "svc/vendor/v/v.go"),
        *("svc/sub/z.go", "lib/a.go"),
    ]
    rows = {"svc/x.go", "svc/kept.go", "svc/skip.go", "svc/gone.go", "svc/sub/z.go", "lib/a.go"}
    _, applies, calls = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=["lib", "svc", "svc/sub"],
        changed=changed,
        tracked=[p for p in changed if p != "svc/gone.go"],
        rows=rows,
        outputs={"svc": svc, "svc/sub": {"files": ["svc/sub/z.go"]}, "lib": "broken"},
        gone_at_target=frozenset({"svc/gone.go"}),
    )
    assert calls == ([(a, ["svc"])] if run == "retry" else [(b, ["lib", "svc", "svc/sub"])])
    # the watermark reaches `c` with the file's rows live and marked at `c`
    assert (state["scip_commit_go"], state.get("scip_stale:go:svc/x.go")) == (c, c)
    assert "svc/x.go" in rows
    assert (c, ["svc/kept.go"], ["svc/gone.go"], ["svc/skip.go", "svc/x.go"]) in applies
    assert sorted(p for _, _, deleted, _ in applies for p in deleted) == ["svc/gone.go"]
    assert "scip_stale:go:svc/vendor/v/v.go" not in state


@pytest.mark.asyncio
@pytest.mark.parametrize("run", ["window", "retry"])
async def test_a_run_that_changes_a_module_s_go_mod_answers_for_every_file_of_it(
    monkeypatch, tmp_path: Path, run: str
) -> None:
    """The window changes only `svc/go.mod`, which can move any edge of `svc`: the harness
    builds `svc` whole, and its delta holds `svc/a.go` but not `svc/x_windows.go`, whose
    rows a batch built for another platform wrote against the module's old graph. The
    run answers for every tracked Go file of `svc`, so its delta marks `svc/x_windows.go`
    at the target, its rows kept, as a full run would. In a retry from the base `svc`
    failed at, that mark takes the place of the unbuilt one its failure wrote for the
    whole module, which the build would otherwise end while the old edges read as
    current. `svc/README.md` is no Go file, and `lib` is not `svc`."""
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    state = {"git_head": c, "scip_commit_go": b}
    if run == "retry":
        unbuilt = f"unbuilt:{a}"
        state |= {
            "scip_commit_go": c,
            "scip_commit_go_retry": json.dumps({"svc": a}),
            "scip_stale:go:svc/a.go": unbuilt,
            "scip_stale:go:svc/x_windows.go": unbuilt,
        }
    tracked = ["lib/l.go", "svc/README.md", "svc/a.go", "svc/go.mod", "svc/x_windows.go"]
    rows = {"lib/l.go", "svc/a.go", "svc/x_windows.go"}
    _, applies, calls = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=["lib", "svc"],
        changed=["svc/go.mod"],
        tracked=tracked,
        rows=rows,
        outputs={"svc": {"files": ["svc/a.go"]}},
    )
    assert calls == [(a if run == "retry" else b, ["svc"])]
    assert applies == [(c, ["svc/a.go"], [], ["svc/x_windows.go"])]
    assert state["scip_stale:go:svc/x_windows.go"] == c and "svc/x_windows.go" in rows
    assert state.get("scip_stale:go:svc/a.go", "") == ""
    assert state["scip_commit_go"] == c


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace", ["go.work", "go.work.sum"])
async def test_a_window_that_changes_only_a_go_work_builds_every_module_below_it_whole(
    monkeypatch, tmp_path: Path, workspace: str
) -> None:
    """`a` replaces `example.com/dep` with `../v1`; the window adds only a root `go.work`
    that uses `./a` and `./b` and replaces the dependency with `./v2`, or its
    `go.work.sum`, and changes no Go file: `a/x.go`'s call into the dependency now
    resolves in `v2`. Every module in the workspace file's directory or below it runs, and
    each runs whole, as for a changed `go.mod`. `v1` and `v2`, which its `use` directives
    leave out, run too, and fail, as the go command refuses a module below a `go.work`
    that does not use it. The harness is a stand-in that proves the selection and what
    the pass does with each outcome, not what Go builds: `a` builds, and its delta marks
    `a/x_windows.go`, which it leaves out, at the target; `b`, `v1` and `v2` fail, and keep
    each of their files with rows stale with the run's base until a run from it builds
    them. Under the harness's `GOFLAGS=-mod=mod`, which `go list` refuses in a workspace,
    every module below a `go.work` fails as `b` does."""
    b, c = "b" * 40, "c" * 40
    state = {"git_head": c, "scip_commit_go": b}
    dirs = ["a", "b", "v1", "v2"]
    tracked = [
        *("a/go.mod", "a/x.go", "a/x_windows.go", "b/go.mod", "b/y.go", "b/z.go", workspace),
        *("v1/go.mod", "v1/dep.go", "v2/go.mod", "v2/dep.go"),
    ]
    rows = {p for p in tracked if p.endswith(".go")}
    outputs = {"a": {"files": ["a/x.go"]}, "b": "broken", "v1": "broken", "v2": "broken"}
    _, applies, calls = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=dirs,
        changed=[workspace],
        tracked=tracked,
        rows=rows,
        outputs=outputs,
    )
    assert calls == [(b, dirs)]
    assert (c, ["a/x.go"], [], ["a/x_windows.go"]) in applies
    assert state["scip_stale:go:a/x_windows.go"] == c
    unbuilt = ["b/y.go", "b/z.go", "v1/dep.go", "v2/dep.go"]
    assert {k: v for k, v in _marks(state).items() if v.startswith("unbuilt:")} == {
        f"scip_stale:go:{p}": f"unbuilt:{b}" for p in unbuilt
    }
    assert json.loads(state["scip_commit_go_retry"]) == dict.fromkeys(["b", "v1", "v2"], b)
    assert state["scip_commit_go"] == c


@pytest.mark.asyncio
@pytest.mark.parametrize("sibling", ["builds", "broken"])
@pytest.mark.parametrize("workspace", [True, False], ids=["root-go-work", "no-go-work"])
async def test_a_go_mod_change_in_a_workspace_builds_each_module_of_it_whole(
    monkeypatch, tmp_path: Path, sibling: str, workspace: bool
) -> None:
    """A root `go.work` uses `./a` and `./b`, both of which require `example.com/dep`, and
    `b/y.go` calls into it. The window bumps only `a/go.mod`: the workspace's MVS can move
    `b`'s edges too, so `b` runs whole beside `a`, and its delta applies `b/y.go`, or, where
    `b` fails, each of its files with rows stays marked with the run's base. Without the
    `go.work`, `a` runs alone."""
    b, c = "b" * 40, "c" * 40
    state = {"git_head": c, "scip_commit_go": b}
    tracked = ["a/go.mod", "a/x.go", "b/go.mod", "b/y.go", "b/z.go", "go.work"]
    rows = {"a/x.go", "b/y.go", "b/z.go"}
    outputs = {"a": {"files": ["a/x.go"]}, "b": {"files": ["b/y.go", "b/z.go"]}}
    if sibling == "broken":
        outputs["b"] = "broken"
    _, applies, calls = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=["a", "b"],
        changed=["a/go.mod"],
        tracked=tracked,
        rows=rows,
        outputs=outputs,
        at_target=("go.work",) if workspace else (),
    )
    assert calls == [(b, ["a", "b"] if workspace else ["a"])]
    assert (c, ["a/x.go"], [], []) in applies
    unbuilt = {k for k, v in _marks(state).items() if v.startswith("unbuilt:")}
    if workspace and sibling == "builds":
        assert (c, ["b/y.go", "b/z.go"], [], []) in applies
    if workspace and sibling == "broken":
        assert unbuilt == {"scip_stale:go:b/y.go", "scip_stale:go:b/z.go"}
    else:
        assert unbuilt == set()
    assert state["scip_commit_go"] == c


@pytest.mark.asyncio
@pytest.mark.parametrize("sibling", ["builds", "broken"])
async def test_a_go_mod_change_a_workspace_uses_from_outside_builds_each_module_of_it_whole(
    monkeypatch, tmp_path: Path, sibling: str
) -> None:
    """`w/go.work` uses `./a` and `../b`, and the window changes only the `replace` in
    `b/go.mod`: the workspace's MVS reads it for `w/a` too, so `w/a` runs whole beside
    `b`, and its delta applies each of its files, or, where `w/a` fails, each of its files
    with rows stays marked with the run's base."""
    b, c = "b" * 40, "c" * 40
    state = {"git_head": c, "scip_commit_go": b}
    tracked = ["b/go.mod", "b/y.go", "w/a/go.mod", "w/a/x.go", "w/a/z.go", "w/go.work"]
    rows = {"b/y.go", "w/a/x.go", "w/a/z.go"}
    outputs: dict[str, Any] = {
        "b": {"files": ["b/y.go"]},
        "w/a": {"files": ["w/a/x.go", "w/a/z.go"]},
    }
    if sibling == "broken":
        outputs["w/a"] = "broken"
    _, applies, calls = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=["b", "w/a"],
        changed=["b/go.mod"],
        tracked=tracked,
        rows=rows,
        outputs=outputs,
        at_target=("w/go.work",),
    )
    assert calls == [(b, ["b", "w/a"])]
    assert (c, ["b/y.go"], [], []) in applies
    unbuilt = {k for k, v in _marks(state).items() if v.startswith("unbuilt:")}
    if sibling == "builds":
        assert (c, ["w/a/x.go", "w/a/z.go"], [], []) in applies
        assert unbuilt == set()
    else:
        assert unbuilt == {"scip_stale:go:w/a/x.go", "scip_stale:go:w/a/z.go"}
    assert state["scip_commit_go"] == c


@pytest.mark.asyncio
@pytest.mark.parametrize("run", ["window", "retry"])
async def test_a_window_that_changes_only_the_file_a_linked_go_mod_leads_to_builds_it_whole(
    monkeypatch, tmp_path: Path, run: str
) -> None:
    """`a/go.mod` is a link to `a/module.txt`, and the window changes only `module.txt`,
    the `replace` the go command reads for `a`: the pass runs `a`, and not `b`, and answers
    for every file of `a`, as for a change of its `go.mod`, so `a/z.go`, which the build's
    index leaves out, keeps its rows as a skipped document. A retry of `a` from an older
    base whose window changed `module.txt` reads it the same way (`_answered`)."""
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    state = {"git_head": c, "scip_commit_go": b}
    outputs: dict[Any, Any] = {"a": {"files": ["a/x.go"]}}
    changed, changed_from = ["a/module.txt"], None
    if run == "retry":
        state["scip_commit_go_retry"] = json.dumps({"a": a})
        changed, changed_from = [], {a: ["a/module.txt"]}
        outputs = {(a, "a"): {"files": ["a/x.go"]}}
    _, applies, calls = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=["a", "b"],
        changed=changed,
        changed_from=changed_from,
        tracked=["a/go.mod", "a/module.txt", "a/x.go", "a/z.go", "b/go.mod", "b/y.go"],
        rows={"a/x.go", "a/z.go", "b/y.go"},
        outputs=outputs,
        at_target=("a/module.txt",),
        links={"a/go.mod": "module.txt"},
    )
    assert calls == [(a if run == "retry" else b, ["a"])]
    assert applies == [(c, ["a/x.go"], [], ["a/z.go"])]
    assert state["scip_commit_go"] == c


@pytest.mark.asyncio
async def test_a_go_edit_beside_a_go_mod_read_through_a_linked_directory_builds_only_it(
    monkeypatch, tmp_path: Path
) -> None:
    """`a/go.mod` leads to `config/../module.txt` and `a/config` to `../v1/dir`, a
    directory the base holds: a window that changes only `a/x.go` leaves what the go
    command reads for `a`, so the pass runs `a` for that file alone and skips nothing, and
    `a/z.go` keeps its rows unmarked. Read as a change of `a/go.mod`, the window would
    build `a` whole and mark every file of it the build's index leaves out."""
    b, c = "b" * 40, "c" * 40
    state = {"git_head": c, "scip_commit_go": b}
    read: list[tuple[str, set[str]]] = []

    async def trees(checkout: Path, commit: str, names: Any) -> set[str]:
        read.append((commit, set(names)))
        return set(names)  # each a directory at the base

    monkeypatch.setattr(w, "_trees_at", trees)
    _, applies, calls = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=["a"],
        changed=["a/x.go"],
        tracked=["a/go.mod", "a/module.txt", "a/x.go", "a/z.go", "v1/module.txt"],
        rows={"a/x.go", "a/z.go"},
        outputs={"a": {"files": ["a/x.go"]}},
        at_target=("a/module.txt", "v1/module.txt", "v1/dir/.keep"),
        links={"a/go.mod": "config/../module.txt", "a/config": "../v1/dir"},
    )
    assert calls == [(b, ["a"])]
    assert applies == [(c, ["a/x.go"], [], [])]
    assert not state.get("scip_stale:go:a/z.go")
    assert read == [(b, {"v1/dir"})]  # `a` and `v1` hold a link or the file read


@pytest.mark.asyncio
@pytest.mark.parametrize("clone", [True, False], ids=["clone holds the target", "clone lacks it"])
async def test_a_full_run_marks_the_files_with_rows_a_module_it_built_does_not_index(
    monkeypatch, tmp_path: Path, clone: bool
) -> None:
    """A full run converts each module whole, so a file with compiler rows that a module it
    built does not index is in no build of this host: `svc/x_darwin.go`, whose rows a
    batch built on another platform wrote, keeps them, marked at the target until a delta
    applies the file, as the next such batch does; this run does not delete what that
    build compiles. `svc/gone.go`, which the target's tree no longer holds, is retired with
    `svc`'s delta, and `empty/e.go` with nothing, as `empty` holds no file the toolchain
    compiles; when the bare clone cannot say what the target holds, both are marked
    instead and keep their rows. `broken` did not build: its file stays, marked unbuilt.
    Another tier's file is not the Go tier's."""
    c = "c" * 40
    state = {"git_head": c, "scip_commit_go": ""}
    rows = {
        *("lib/a.go", "svc/kept.go", "svc/x_darwin.go", "svc/gone.go"),
        *("empty/e.go", "broken/b.go"),
    }
    _, applies, _ = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=["broken", "empty", "lib", "svc"],
        changed=[],
        tracked=[],
        rows=rows | {"src/a.cpp"},
        outputs={
            "lib": {"files": ["lib/a.go"]},
            "svc": {"files": ["svc/kept.go"]},
            "empty": "skip",
            "broken": "broken",
        },
        gone_at_target=frozenset({"svc/gone.go", "empty/e.go"}),
        clone_holds_target=clone,
    )
    if clone:
        expected = [
            (c, [], ["empty/e.go"], []),
            (c, ["lib/a.go"], [], []),
            (c, ["svc/kept.go"], ["svc/gone.go"], ["svc/x_darwin.go"]),
        ]
    else:
        expected = [
            (c, [], [], ["empty/e.go"]),
            (c, ["lib/a.go"], [], []),
            (c, ["svc/kept.go"], [], ["svc/gone.go", "svc/x_darwin.go"]),
        ]
    assert sorted(applies) == expected
    stale = ["svc/x_darwin.go"] if clone else ["empty/e.go", "svc/gone.go", "svc/x_darwin.go"]
    assert _marks(state) == {
        "scip_stale:go:broken/b.go": "unbuilt:",
        **{f"scip_stale:go:{p}": c for p in stale},
    }
    assert state["scip_commit_go"] == c


@pytest.mark.asyncio
async def test_a_full_run_answers_for_a_go_file_that_holds_edges_alone(
    monkeypatch, tmp_path: Path
) -> None:
    """`svc/x_linux.go` and `svc/x_darwin.go` define one name for their platforms, and a
    symbol row is keyed by its name across the namespace: the file applied last holds it,
    so `svc/x_darwin.go`, which a batch built for another platform wrote, holds edges
    alone, and so does `broken/y_darwin.go`. A full run answers for every path with a
    compiler row (`live_scip_rowed_paths`), not only those with a symbol: `svc`'s build
    leaves `svc/x_darwin.go` out and its delta marks it at the target, its rows kept, and
    `broken`, which does not build, has both its files marked unbuilt."""
    c = "c" * 40
    state = {"git_head": c, "scip_commit_go": ""}
    rows = {"svc/x_linux.go", "svc/x_darwin.go", "broken/y_linux.go", "broken/y_darwin.go"}
    _, applies, _ = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=["broken", "svc"],
        changed=[],
        tracked=[],
        rows=rows,
        outputs={"svc": {"files": ["svc/x_linux.go"]}, "broken": "broken"},
        edges_only=frozenset({"svc/x_darwin.go", "broken/y_darwin.go"}),
    )
    assert applies == [(c, ["svc/x_linux.go"], [], ["svc/x_darwin.go"])]
    assert _marks(state) == {
        "scip_stale:go:svc/x_darwin.go": c,
        "scip_stale:go:broken/y_darwin.go": "unbuilt:",
        "scip_stale:go:broken/y_linux.go": "unbuilt:",
    }
    assert state["scip_commit_go"] == c


@pytest.mark.asyncio
@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside lib"])
async def test_the_go_files_of_a_removed_module_that_no_module_holds_are_retired(
    monkeypatch, tmp_path: Path, beside: bool
) -> None:
    """`svc/go.mod` and `lib/go.mod`, no root module: the window deletes `svc/go.mod` and
    changes the call in `svc/main.go`. The target's checkout lists only `lib`, so no module
    holds `svc/main.go`, nor `svc/util.go`, which the window left as it was, and no build
    compiles them: their compiler rows describe a module that is gone. The pass retires
    them, as a deletion does, before the watermark moves, whether the window has no module
    to run or also runs `lib`, and the mark an earlier failure of `svc` left ends with
    them. `svc/README.md` is no Go file, and `lib`'s file is its delta's."""
    b, c = "b" * 40, "c" * 40
    state = {"git_head": c, "scip_commit_go": b, "scip_stale:go:svc/util.go": f"unbuilt:{'a' * 40}"}
    changed = ["svc/go.mod", "svc/main.go", *(["lib/a.go"] if beside else [])]
    rows = {"svc/main.go", "svc/util.go", "lib/a.go"}
    repo, applies, calls = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=["lib"],
        changed=changed,
        tracked=["lib/a.go", "svc/README.md", "svc/main.go", "svc/util.go"],
        rows=rows,
        outputs={"lib": {"files": ["lib/a.go"]}},
    )
    assert calls == ([(b, ["lib"])] if beside else [])
    assert (c, [], ["svc/main.go", "svc/util.go"], []) in applies
    deleted = sorted(p for _, _, gone, _ in applies for p in gone)
    assert deleted == ["svc/main.go", "svc/util.go"]
    assert rows == {"lib/a.go"} and _marks(state) == {"scip_stale:go:svc/util.go": ""}
    retired = repo.writes.index("apply:svc/main.go,svc/util.go")
    assert retired < repo.writes.index("scip_commit_go")
    assert state["scip_commit_go"] == c


@pytest.mark.asyncio
async def test_a_full_run_retires_the_go_files_with_rows_that_no_module_holds(
    monkeypatch, tmp_path: Path
) -> None:
    """A full run answers for every file with compiler rows: `old/o.go`, whose module is
    gone, is in no module of the target and no build, and is retired, though the tree
    still holds it; `svc`'s files are its delta's, and another tier's file is not the Go
    tier's."""
    c = "c" * 40
    state = {"git_head": c, "scip_commit_go": ""}
    _, applies, _ = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=["svc"],
        changed=[],
        tracked=[],
        rows={"svc/a.go", "old/o.go", "old/x.cpp"},
        outputs={"svc": {"files": ["svc/a.go"]}},
    )
    assert sorted(applies) == [(c, [], ["old/o.go"], []), (c, ["svc/a.go"], [], [])]
    assert state["scip_commit_go"] == c


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["builds", "broken"])
async def test_the_files_a_removed_module_hands_to_the_module_above_it_run_with_it(
    monkeypatch, tmp_path: Path, root: str
) -> None:
    """The window deletes `svc/go.mod` under a root module, which now holds `svc/main.go`
    and `svc/util.go` (the harness converts both in the root's run, though the window left
    `svc/util.go` as it was, `run_go_monorepo_delta.sh`); `svc/sub` stays a module. The
    window runs the root, whose delta here leaves out `svc/util.go`: its rows, from `svc`'s
    build, stay, marked at the target as a file a built module leaves out is. When the
    root does not build, both files are marked from the window's base, as changed files of
    a module that did not build are. No row is retired."""
    b, c = "b" * 40, "c" * 40
    state = {"git_head": c, "scip_commit_go": b}
    rows = {"main.go", "svc/main.go", "svc/util.go", "svc/sub/x.go"}
    repo, applies, calls = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=["", "svc/sub"],
        changed=["svc/go.mod", "svc/main.go"],
        tracked=[
            "go.mod",
            "main.go",
            "svc/main.go",
            "svc/util.go",
            "svc/sub/go.mod",
            "svc/sub/x.go",
        ],
        rows=rows,
        outputs={".": "broken" if root == "broken" else {"files": ["svc/main.go"]}},
    )
    assert calls == [(b, ["."])]
    if root == "builds":
        assert applies == [(c, ["svc/main.go"], [], ["svc/util.go"])]
        assert _marks(state) == {"scip_stale:go:svc/util.go": c}
    else:
        assert not applies
        marked = {f"scip_stale:go:svc/{p}": f"unbuilt:{b}" for p in ("main.go", "util.go")}
        assert _marks(state) == marked
    assert rows == {"main.go", "svc/main.go", "svc/util.go", "svc/sub/x.go"}
    assert state["scip_commit_go"] == c


@pytest.mark.asyncio
@pytest.mark.parametrize("own", [False, True], ids=["added since its base", "at its base"])
async def test_a_retry_runs_in_full_for_a_file_a_removed_module_hands_back_since_its_base(
    monkeypatch, tmp_path: Path, own: bool
) -> None:
    """The root owned `svc/x.go` at `a`. At `b` a window added `svc/go.mod`, another module,
    and changed `main.go`: `svc` built `svc/x.go` and the root failed, owed from `a`. At `c`
    the branch is back at `a`'s tree, so the `b..c` window hands `svc/x.go` back to the
    root, while the root's run from `a` finds no change and builds nothing: the rows `svc`
    built would read as current. The root runs in full, and its delta applies the file.
    When `svc` was a module at `a` already, the run from `a` lists its removal and hands the
    file on itself (`run_go_monorepo_delta.sh`): it stays a run from `a`."""
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    state = {"git_head": c, "scip_commit_go": b, "scip_commit_go_retry": json.dumps({".": a})}
    rows = {"main.go", "svc/x.go"}
    window = ["main.go", "svc/go.mod"]
    _, applies, calls = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=[""],
        changed=window,
        changed_from={a: window if own else []},
        tracked=["go.mod", "main.go", "svc/x.go"],
        rows=rows,
        outputs={
            (a, "."): {"files": ["main.go", "svc/x.go"]} if own else "skip",
            ("--full", "."): {"files": ["main.go", "svc/x.go"]},
        },
    )
    assert calls == [(a if own else "--full", ["."])]
    assert applies == [(c, ["main.go", "svc/x.go"], [], [])]
    assert not _marks(state)
    assert state["scip_commit_go"] == c
    assert state["scip_commit_go_retry"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("rowed", [True, False], ids=["with rows", "without rows"])
async def test_a_retry_runs_in_full_for_a_file_a_removed_module_deleted_since_its_base(
    monkeypatch, tmp_path: Path, rowed: bool
) -> None:
    """As above, but the `b..c` window deletes `svc/y.go` with `svc/go.mod`: no module hands
    it on, the root holds its path at `c`, and the root's run from `a`, where it did not
    exist, lists no deletion of it, so the rows `svc` built would stay. The root's full run
    retires them, the file gone at the target. A deleted file with no rows asks for no
    full run: the root runs from `a`."""
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    state = {"git_head": c, "scip_commit_go": b, "scip_commit_go_retry": json.dumps({".": a})}
    rows = {"main.go", "svc/y.go"} if rowed else {"main.go"}
    _, applies, calls = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=[""],
        changed=["svc/go.mod", "svc/y.go"],
        changed_from={a: []},
        tracked=["go.mod", "main.go"],
        rows=rows,
        outputs={(a, "."): "skip", ("--full", "."): {"files": ["main.go"]}},
        gone_at_target=frozenset({"svc/y.go"}),
    )
    assert calls == ([("--full", ["."])] if rowed else [(a, ["."])])
    assert applies == ([(c, ["main.go"], ["svc/y.go"], [])] if rowed else [])
    assert rows == {"main.go"}
    assert state["scip_commit_go"] == c


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["builds", "fails"])
async def test_a_retried_module_the_branch_no_longer_holds_leaves_its_marks_to_the_module_above(
    monkeypatch, tmp_path: Path, root: str
) -> None:
    """The root held `svc/old.go` at `a`. `b` added `svc/go.mod`, `svc` failed from `a`, and
    its pass wrote the file's unbuilt mark and stopped before its move. `d` takes
    `svc/go.mod` out again and changes `lib/other.go` alone: the window from `a` names
    nothing of `svc`, which is no module of `d`. The root holds the file at `d` and runs
    from `a` in `svc`'s place: it finds no change and ends the mark, or fails and stays
    owed from `a`, the mark standing. `svc` leaves the key either way."""
    a, d = "a" * 40, "d" * 40
    state = {
        "git_head": d,
        "scip_commit_go": a,
        "scip_commit_go_retry": json.dumps({"svc": a}),
        "scip_stale:go:svc/old.go": f"unbuilt:{a}",
    }
    _, applies, calls = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=["", "lib"],
        changed=["lib/other.go"],
        tracked=["go.mod", "main.go", "svc/old.go", "lib/go.mod", "lib/other.go"],
        rows={"main.go", "svc/old.go", "lib/other.go"},
        outputs={".": "skip" if root == "builds" else "broken", "lib": {"files": ["lib/other.go"]}},
    )
    assert calls == [(a, [".", "lib"])]
    assert applies == [(d, ["lib/other.go"], [], [])]
    ended = "" if root == "builds" else f"unbuilt:{a}"
    assert _marks(state) == {"scip_stale:go:svc/old.go": ended}
    assert state["scip_commit_go"] == d
    owed = "" if root == "builds" else json.dumps({".": a})
    assert state["scip_commit_go_retry"] == owed


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["builds", "fails"])
@pytest.mark.parametrize("file", ["handed", "deleted"])
async def test_a_retried_module_the_window_takes_out_hands_its_marks_to_the_window_s_run(
    monkeypatch, tmp_path: Path, root: str, file: str
) -> None:
    """The root held `svc/old.go` at `a`. `b` added `svc/go.mod`, `svc` failed from `a`, the
    file was marked unbuilt from there, and the pass moved to `b`. `d` takes `svc/go.mod`
    out again, with the file or not, and changes `lib/other.go`: the window from `b` names
    the removal and hands the file on to the root (`_handed_on`), or deletes it, so no
    module is owed from `a` in `svc`'s place. The root runs from `b` beside `lib`, not in
    full, and its delta applies or deletes the file, which ends its mark (`apply_delta`);
    where the root fails it is owed from `b`, whose run answers for the file again, and
    the mark stands until then."""
    a, b, d = "a" * 40, "b" * 40, "d" * 40
    state = {
        "git_head": d,
        "scip_commit_go": b,
        "scip_commit_go_retry": json.dumps({"svc": a}),
        "scip_stale:go:svc/old.go": f"unbuilt:{a}",
    }
    builds, handed = root == "builds", file == "handed"
    window = ["svc/go.mod", "lib/other.go", *([] if handed else ["svc/old.go"])]
    tree = ["go.mod", "main.go", *(["svc/old.go"] if handed else []), "lib/go.mod", "lib/other.go"]
    root_delta = {"files": ["svc/old.go"]} if handed else {"deleted": ["svc/old.go"]}
    _, applies, calls = await _retiring_pass(
        monkeypatch,
        tmp_path,
        state,
        dirs=["", "lib"],
        changed=window,
        changed_from={a: ["lib/other.go"]},
        tracked=tree,
        rows={"main.go", "svc/old.go", "lib/other.go"},
        outputs={
            (b, "."): root_delta if builds else "broken",
            ("--full", "."): {"files": ["main.go", *(["svc/old.go"] if handed else [])]},
            "lib": {"files": ["lib/other.go"]},
        },
        gone_at_target=frozenset() if handed else frozenset({"svc/old.go"}),
    )
    assert calls == [(b, [".", "lib"])]
    lib = (d, ["lib/other.go"], [], [])
    if builds:
        held = (d, ["svc/old.go"], [], []) if handed else (d, [], ["svc/old.go"], [])
        assert applies == [held, lib]
    else:
        assert applies == [lib]
        assert _marks(state) == {"scip_stale:go:svc/old.go": f"unbuilt:{a}"}
    assert state["scip_commit_go"] == d
    assert state["scip_commit_go_retry"] == ("" if builds else json.dumps({".": b}))


@pytest.mark.asyncio
async def test_a_full_retry_the_branch_takes_out_again_leaves_its_earlier_base_s_marks_to_the_module_above(
    monkeypatch, tmp_path: Path
) -> None:
    """The root held `svc/old.go` at `a`. `b` adds `svc/go.mod`: `svc` fails from `a`, its
    pass marks the file unbuilt from `a` and stops before its move. The next pass builds
    `svc` from `a`, owes it in full before its apply (`_owe_whole`) and stops there. `d`
    puts `a`'s tree back, so `svc` is no module of `d`, and its entry names a full run's
    base, not the `a` of the file's mark. The root holds the file at `d` and runs in full
    in `svc`'s place: its delta applies the file, which ends the mark, and the pass after
    it finds the tier current."""
    a, b, d = "a" * 40, "b" * 40, "d" * 40
    state = {"git_head": b, "scip_commit_go": a}
    rows = {"main.go", "svc/old.go"}
    at_b = {
        "dirs": ["", "svc"],
        "changed": ["svc/go.mod"],
        "tracked": ["go.mod", "main.go", "svc/go.mod", "svc/old.go"],
    }
    for stop, svc in [
        ("_move_watermark", "broken"),
        ("open_tier_delta", {"files": ["svc/old.go"]}),
    ]:
        with monkeypatch.context() as stopped:
            stopped.setattr(w, stop, AsyncMock(side_effect=TimeoutError(stop)))
            host = Path(tempfile.mkdtemp(dir=tmp_path))
            await _retiring_pass(
                monkeypatch, host, state, rows=rows, outputs={"svc": svc}, stops=True, **at_b
            )
    assert state["scip_commit_go"] == a
    assert json.loads(state["scip_commit_go_retry"]) == {"svc": ""}
    assert _marks(state) == {"scip_stale:go:svc/old.go": f"unbuilt:{a}"}
    state["git_head"] = d
    runs = []
    for _ in range(2):
        _, applies, calls = await _retiring_pass(
            monkeypatch,
            Path(tempfile.mkdtemp(dir=tmp_path)),
            state,
            dirs=[""],
            changed=[],
            tracked=["go.mod", "main.go", "svc/old.go"],
            rows=rows,
            outputs={("--full", "."): {"files": ["main.go", "svc/old.go"]}},
        )
        runs.append((calls, applies))
    assert _marks(state) == {"scip_stale:go:svc/old.go": ""}
    assert state["scip_commit_go"] == d
    assert state["scip_commit_go_retry"] == ""
    assert runs == [([("--full", ["."])], [(d, ["main.go", "svc/old.go"], [], [])]), ([], [])]


@pytest.mark.asyncio
async def test_a_retried_module_the_window_takes_out_stays_owed_until_the_pass_s_move_lands(
    monkeypatch, tmp_path: Path
) -> None:
    """The root holds `svc/old.go` at `a`. `b` adds `svc/go.mod`: `svc` fails from `a`, the
    file is marked unbuilt from there, and the pass moves to `b`. `c` takes `svc/go.mod` out
    again: the window from `b` hands the file on to the root, which fails, and the pass
    stops at its move, so the key still owes `svc` from `a` beside the root from `b`. `d`
    puts `b`'s tree back, and the window from `b`, which no move left, names nothing: `svc`
    runs from `a` and applies the file, which ends its mark, the root's run from `b` finds
    nothing to build, and the pass after it finds the tier current."""
    a, b, c, d = (n * 40 for n in "abcd")
    state = {"git_head": b, "scip_commit_go": a}
    rows = {"main.go", "svc/old.go"}
    with_svc = {"dirs": ["", "svc"], "tracked": ["go.mod", "main.go", "svc/go.mod", "svc/old.go"]}
    await _retiring_pass(
        monkeypatch,
        Path(tempfile.mkdtemp(dir=tmp_path)),
        state,
        changed=["svc/go.mod"],
        rows=rows,
        outputs={"svc": "broken"},
        **with_svc,
    )
    assert state["scip_commit_go"] == b
    assert json.loads(state["scip_commit_go_retry"]) == {"svc": a}
    assert _marks(state) == {"scip_stale:go:svc/old.go": f"unbuilt:{a}"}
    state["git_head"] = c
    await _retiring_pass(
        monkeypatch,
        Path(tempfile.mkdtemp(dir=tmp_path)),
        state,
        dirs=[""],
        changed=["svc/go.mod"],
        tracked=["go.mod", "main.go", "svc/old.go"],
        rows=rows,
        outputs={".": "broken"},
        stop="move",
    )
    assert state["scip_commit_go"] == b
    assert json.loads(state["scip_commit_go_retry"]) == {".": b, "svc": a}
    assert _marks(state) == {"scip_stale:go:svc/old.go": f"unbuilt:{a}"}
    state["git_head"] = d
    runs = []
    for _ in range(2):
        _, applies, calls = await _retiring_pass(
            monkeypatch,
            Path(tempfile.mkdtemp(dir=tmp_path)),
            state,
            changed=[],
            changed_from={a: ["svc/go.mod"]},
            rows=rows,
            outputs={".": "skip", "svc": {"files": ["svc/old.go"]}},
            **with_svc,
        )
        runs.append((calls, applies))
    assert _marks(state) == {"scip_stale:go:svc/old.go": ""}
    assert runs == [([(a, ["svc"]), (b, ["."])], [(d, ["svc/old.go"], [], [])]), ([], [])]
    assert state["scip_commit_go"] == d
    assert state["scip_commit_go_retry"] == ""


@pytest.mark.asyncio
async def test_a_retried_module_the_window_takes_out_outlives_a_stop_after_the_move_landed(
    monkeypatch, tmp_path: Path
) -> None:
    """The root holds `svc/old.go` at `a`. `b` adds `svc/go.mod`: `svc` fails from `a`, the
    file is marked unbuilt from there, and the pass moves to `b`. `c` takes `svc/go.mod` out
    again, and the root, which the window hands the file on to, fails: the pass's move
    lands, and the pass stops at the end of the unbuilt marks, before its write of the key,
    which still owes `svc` from `a` beside the root from `b`. The next pass, at `c` too,
    reads that entry as one no window from the moved watermark takes out (`_known_retry`):
    the root, which holds the file marked from `a` and which the key owes from `b`, runs
    in full in `svc`'s place. Its delta applies the file, which ends the mark, the key is
    left empty, and the pass after it finds the tier current."""
    a, b, c = (n * 40 for n in "abc")
    state = {"git_head": b, "scip_commit_go": a}
    rows = {"main.go", "svc/old.go"}
    no_svc = {"dirs": [""], "tracked": ["go.mod", "main.go", "svc/old.go"]}
    await _retiring_pass(
        monkeypatch,
        Path(tempfile.mkdtemp(dir=tmp_path)),
        state,
        dirs=["", "svc"],
        changed=["svc/go.mod"],
        tracked=["go.mod", "main.go", "svc/go.mod", "svc/old.go"],
        rows=rows,
        outputs={"svc": "broken"},
    )
    state["git_head"] = c
    await _retiring_pass(
        monkeypatch,
        Path(tempfile.mkdtemp(dir=tmp_path)),
        state,
        changed=["svc/go.mod"],
        rows=rows,
        outputs={".": "broken"},
        stop="end",
        **no_svc,
    )
    assert state["scip_commit_go"] == c
    assert json.loads(state["scip_commit_go_retry"]) == {".": b, "svc": a}
    assert _marks(state) == {"scip_stale:go:svc/old.go": f"unbuilt:{a}"}
    runs = []
    for _ in range(2):
        _, applies, calls = await _retiring_pass(
            monkeypatch,
            Path(tempfile.mkdtemp(dir=tmp_path)),
            state,
            changed=[],
            changed_from={b: ["svc/go.mod"]},
            rows=rows,
            outputs={("--full", "."): {"files": ["main.go", "svc/old.go"]}},
            **no_svc,
        )
        runs.append((calls, applies))
    assert runs == [([("--full", ["."])], [(c, ["main.go", "svc/old.go"], [], [])]), ([], [])]
    assert _marks(state) == {"scip_stale:go:svc/old.go": ""}
    assert state["scip_commit_go"] == c
    assert state["scip_commit_go_retry"] == ""


@pytest.mark.asyncio
async def test_a_retried_root_that_gives_its_files_to_an_added_module_stays_owed_until_the_pass_s_move_lands(
    monkeypatch, tmp_path: Path
) -> None:
    """`svc` holds `svc/old.go` at `a`. `b` takes `svc/go.mod` out: the window hands the
    file on to the root, which fails from `a`, the file is marked unbuilt from there, and
    the pass moves to `b`. `c` puts `svc/go.mod` back, so `svc` holds the file again: the
    root's run from `a` finds nothing to build, `svc`'s from `b` fails, and the pass stops
    at its move. The root stays owed from `a`, as only a move drops a module a run built:
    `d` puts `b`'s tree back, and the root's run from `a` hands the file on again and
    applies it, which ends its mark."""
    a, b, c, d = (n * 40 for n in "abcd")
    state = {"git_head": b, "scip_commit_go": a}
    rows = {"main.go", "svc/old.go"}
    no_svc = {"dirs": [""], "tracked": ["go.mod", "main.go", "svc/old.go"]}
    with_svc = {"dirs": ["", "svc"], "tracked": ["go.mod", "main.go", "svc/go.mod", "svc/old.go"]}
    await _retiring_pass(
        monkeypatch,
        Path(tempfile.mkdtemp(dir=tmp_path)),
        state,
        changed=["svc/go.mod"],
        rows=rows,
        outputs={".": "broken"},
        **no_svc,
    )
    assert state["scip_commit_go"] == b
    assert json.loads(state["scip_commit_go_retry"]) == {".": a}
    assert _marks(state) == {"scip_stale:go:svc/old.go": f"unbuilt:{a}"}
    state["git_head"] = c
    _, _, calls = await _retiring_pass(
        monkeypatch,
        Path(tempfile.mkdtemp(dir=tmp_path)),
        state,
        changed=["svc/go.mod"],
        changed_from={a: []},
        rows=rows,
        outputs={".": "skip", "svc": "broken"},
        stop="move",
        **with_svc,
    )
    assert calls == [(a, ["."]), (b, ["svc"])]
    assert state["scip_commit_go"] == b
    assert json.loads(state["scip_commit_go_retry"]) == {".": a, "svc": b}
    state["git_head"] = d
    runs = []
    for _ in range(2):
        _, applies, calls = await _retiring_pass(
            monkeypatch,
            Path(tempfile.mkdtemp(dir=tmp_path)),
            state,
            changed=[],
            changed_from={a: ["svc/go.mod"]},
            rows=rows,
            outputs={".": {"files": ["svc/old.go"]}},
            **no_svc,
        )
        runs.append((calls, applies))
    assert _marks(state) == {"scip_stale:go:svc/old.go": ""}
    assert runs == [([(a, ["."])], [(d, ["svc/old.go"], [], [])]), ([], [])]
    assert state["scip_commit_go"] == d
    assert state["scip_commit_go_retry"] == ""


@pytest.mark.asyncio
async def test_a_dropped_retry_key_owes_each_module_that_holds_a_file_it_marked() -> None:
    """`svc` and `../x` are no modules of the checkout. `svc/old.go` and `svc/deep/y.go`
    hold marks from `a`, `svc`'s base: the root, which holds the first, is owed from `a`,
    and `svc/deep`, which holds the second and which the map owes from `c`, in full, as no
    run from either base ends the other's marks. `svc/kept.go` is marked from another base,
    `web/z.go` lies under no dropped key, and `../x` holds no file: no other module is owed,
    and `lib` stays owed from `a`."""
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    state = {
        "scip_stale:go:svc/old.go": f"unbuilt:{a}",
        "scip_stale:go:svc/deep/y.go": f"unbuilt:{a}",
        "scip_stale:go:svc/kept.go": f"unbuilt:{b}",
        "scip_stale:go:web/z.go": f"unbuilt:{a}",
    }
    retry = {"svc": a, "../x": a, "svc/deep": c, "lib": a}
    dirs = ["", "lib", "svc/deep", "web"]
    known = await w._known_retry(_marked_repo(state), _Cfg(), dirs, retry, ())
    assert known == {".": a, "svc/deep": "", "lib": a}


@pytest.mark.asyncio
async def test_a_dropped_full_retry_key_owes_in_full_each_module_that_holds_a_file_left_unbuilt() -> (
    None
):
    """`svc`, no module of the checkout, is owed from a full run's base, which can have
    taken the place of the commit it was owed from (`_owe_whole`). The root, which holds
    `svc/old.go`, marked unbuilt from `a`, and `svc/gen`, which holds `svc/gen/z.go`,
    marked so from the full run's base, are owed in full. A skipped document's mark
    (`svc/tool/x.go`) and a revision mark (`svc/tool/y.go`) are no unbuilt marks, and
    `web/w.go` lies under no dropped key: `svc/tool` and `web` are not owed."""
    a, c = "a" * 40, "c" * 40
    state = {
        "scip_stale:go:svc/old.go": f"unbuilt:{a}",
        "scip_stale:go:svc/gen/z.go": "unbuilt:",
        "scip_stale:go:svc/tool/x.go": c,
        "scip_stale:go:svc/tool/y.go": f"revision:{c}",
        "scip_stale:go:web/w.go": f"unbuilt:{a}",
    }
    dirs = ["", "svc/gen", "svc/tool", "web"]
    known = await w._known_retry(_marked_repo(state), _Cfg(), dirs, {"svc": ""}, ())
    assert known == {".": "", "svc/gen": ""}


_GROUPED_PATHS = [
    "main.go",
    "svc/main.go",
    "svc/internal/tool/x.go",
    "svc/internal/y.Go",
    "svc/sub/z.go",
    "svc/subx/w.go",
    "lib/a.go",
    "libx/b.go",
    "svc/README.md",
    "docs/go.mod",
]


@pytest.mark.parametrize(
    ("dirs", "grouped"),
    [
        (
            ["", "svc", "svc/internal/tool", "lib"],
            {
                ".": {"main.go", "libx/b.go"},
                "svc": {"svc/main.go", "svc/internal/y.Go", "svc/sub/z.go", "svc/subx/w.go"},
                "svc/internal/tool": {"svc/internal/tool/x.go"},
                "lib": {"lib/a.go"},
            },
        ),
        (
            ["svc", "svc/sub/"],
            {
                None: {"main.go", "lib/a.go", "libx/b.go"},
                "svc": {
                    *("svc/main.go", "svc/internal/tool/x.go", "svc/internal/y.Go"),
                    "svc/subx/w.go",
                },
                "svc/sub": {"svc/sub/z.go"},
            },
        ),
    ],
    ids=["root module", "no root module"],
)
def test_files_by_module_follow_the_module_index_rule(
    dirs: list[str], grouped: dict[str | None, set[str]]
) -> None:
    """`_by_module` walks each Go file's directories up against the module dirs: the
    nearest above it holds it (`svc/subx/w.go` is not `svc/sub`'s, nor `libx/b.go`
    `lib`'s), one under no module is under None, and a file that is no Go file is in none.
    `module_files` and `modules_for_window` read it by the same rule."""
    assert w._by_module(_GROUPED_PATHS, dirs) == grouped
    for module, files in grouped.items():
        if module is not None:
            assert w.module_files(_GROUPED_PATHS, dirs, {module}) == sorted(files)
    assert w.modules_for_window(_GROUPED_PATHS, dirs) == sorted(
        {*(m for m in grouped if m is not None), *(["."] if "" in dirs else [])}
    )


def test_removed_modules_are_the_go_mod_dirs_the_target_lacks() -> None:
    changed = ["svc/go.mod", "lib/go.mod", "go.mod", "svc/go.sum", "x/go.mod.bak", "a/b/go.mod"]
    assert w.removed_modules(changed, ["lib", "a"]) == {"svc", ".", "a/b"}
    assert w.removed_modules(changed, ["", "lib", "svc", "a/b"]) == set()


def _marked_repo(state: dict[str, str]) -> AsyncMock:
    """`_stateful_repo` whose stale marks are the `scip_stale:` keys of `state`."""

    async def marks(org, ns, tier, *, value="", value_prefix=""):
        prefix = f"scip_stale:{tier}:"
        return {
            k.removeprefix(prefix)
            for k, v in state.items()
            if k.startswith(prefix)
            and v
            and (not value or v == value)
            and v.startswith(value_prefix)
        }

    async def set_states(org, ns, values):
        state.update(values)

    repo = _stateful_repo(state)
    repo.scip_stale_marks.side_effect = marks
    repo.scip_revision_marks.return_value = {}
    repo.set_states.side_effect = set_states
    return repo


@pytest.mark.asyncio
async def test_a_retry_ends_the_marks_and_the_retry_only_of_the_modules_whose_output_it_read(
    monkeypatch, tmp_path: Path
) -> None:
    """`a/b`, `a__b` and `c` retry from `a`. The harness exits 0 and prints `a/b` and `a__b`
    as built, but leaves only `a__b`'s delta, as when both wrote one name, and skips `c`
    with no Go change: `a__b`'s and `c`'s marks and retries end, while `a/b` keeps its mark
    and its retry and fails the tier, as a module that did not build does."""
    from server.code.app.index import scip_delta
    from server.code.domain.index import tier_health

    base, target = "a" * 40, "c" * 40
    modules = ["a/b", "a__b", "c"]
    state = {
        "git_head": target,
        "scip_commit_go": target,
        "scip_commit_go_retry": json.dumps(dict.fromkeys(modules, base)),
        **{f"scip_stale:go:{m}/main.go": f"unbuilt:{base}" for m in modules},
    }

    async def fake_harness(co, base_, head, out_dir, selected, cfg):
        files = [{"path": "a__b/main.go", "symbols": [], "edges": []}]
        delta = {"delta_version": 1, "commit": head, "files": files}
        (out_dir / "a__b.json").write_text(json.dumps(delta))
        (out_dir / "c.skip").touch()
        return Unmasked(b"done a/b\ndone a__b\nskip c (no Go change in window)\n")

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=modules))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["a/b/main.go"]))
    monkeypatch.setattr(
        scip_delta, "apply_delta", AsyncMock(return_value=scip_delta.ScipApplyStats())
    )
    monkeypatch.setattr(scip_delta, "uncovered_of", AsyncMock(return_value=set()))
    repo = _marked_repo(state)
    rows_behind_replica(repo, {"a/b/main.go"})
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert res.modules_indexed == 1
    assert _marks(state) == {
        "scip_stale:go:a/b/main.go": f"unbuilt:{base}",
        "scip_stale:go:a__b/main.go": "",
        "scip_stale:go:c/main.go": "",
    }
    assert json.loads(state["scip_commit_go_retry"]) == {"a/b": base}
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.failing and record.kind == "module" and "a/b" in record.error


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["delta", "nothing to build"])
async def test_a_window_reads_back_a_module_whose_name_is_too_long_for_a_file(
    monkeypatch, tmp_path: Path, output: str
) -> None:
    """A module whose name would not fit a file name has its delta written as
    `=<SHA-256 of its dir>.json`, or its marker as `.skip` (`output_name`). A window run
    applies that delta and reads the module back against the run's modules: the mark from
    the window's base ends, nothing is retried, and the tier is ok."""
    from server.code.app.index import scip_delta
    from server.code.domain.index import tier_health

    long_dir = "/".join(["module"] * 40)
    base, target = "b" * 40, "c" * 40
    state = {
        "git_head": target,
        "scip_commit_go": base,
        f"scip_stale:go:{long_dir}/x.go": f"unbuilt:{base}",
    }
    applied: list[list[str]] = []

    async def fake_harness(co, base_, head, out_dir, modules, cfg):
        assert (base_, modules) == (base, [long_dir])
        name = "=" + hashlib.sha256(long_dir.encode()).hexdigest()
        if output == "delta":
            files = [{"path": f"{long_dir}/x.go", "symbols": [], "edges": []}]
            delta = {"delta_version": 1, "commit": head, "files": files}
            (out_dir / f"{name}.json").write_text(json.dumps(delta))
        else:
            (out_dir / f"{name}.skip").touch()
        return Unmasked(b"")

    async def apply(repo, org, ns, delta, *, tier):
        applied.append(delta.paths)
        return scip_delta.ScipApplyStats()

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=[long_dir]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[f"{long_dir}/x.go"]))
    monkeypatch.setattr(scip_delta, "apply_delta", apply)
    monkeypatch.setattr(scip_delta, "uncovered_of", AsyncMock(return_value=set()))
    p1, p2 = _patched(_marked_repo(state), [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert applied == ([[f"{long_dir}/x.go"]] if output == "delta" else [])
    assert not res.modules_skipped and res.modules_indexed == len(applied)
    assert _marks(state) == {f"scip_stale:go:{long_dir}/x.go": ""}
    assert not state.get("scip_commit_go_retry") and state["scip_commit_go"] == target
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"


@pytest.mark.asyncio
async def test_a_module_the_harness_marks_as_having_nothing_to_build_is_accounted_for(
    monkeypatch, tmp_path: Path
) -> None:
    """The harness marks a module it had nothing to build in with an empty `<name>.skip`
    beside the deltas. The output the worker reads holds only the job's last MiB, which can
    cut the module's `skip` line: read from the marker, the retry ends the module's mark and
    its retry entry and fails nothing."""
    from server.code.app.index import scip_delta
    from server.code.domain.index import tier_health

    base = "a" * 40
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "c" * 40,
        "scip_commit_go_retry": json.dumps({"svc": base}),
        "scip_stale:go:svc/a.go": f"unbuilt:{base}",
    }

    async def fake_harness(co, base_, head, out_dir, modules, cfg):
        (out_dir / "svc.skip").touch()
        return Unmasked(b"")  # its line was cut with the head of the output

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[]))
    monkeypatch.setattr(scip_delta, "uncovered_of", AsyncMock(return_value=set()))
    p1, p2 = _patched(_marked_repo(state), [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert not res.modules_skipped and res.modules_indexed == 0
    assert _marks(state) == {"scip_stale:go:svc/a.go": ""}
    assert state["scip_commit_go_retry"] == ""
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("run", ["no delta", "held"])
async def test_a_module_line_names_the_module_as_the_harness_prints_it(
    monkeypatch, tmp_path: Path, run: str
) -> None:
    """The line for a module the harness wrote no delta for, or whose run a refusal holds,
    names its directory as the harness prints it (`dir_token`). Written as is, a directory
    holding a line break splits the record's line, and one spelling `FileRefused: ` after it
    reads back as a refusal's cause (`_refusal_cause`)."""
    from server.code.domain.index import tier_health

    weird, token = "svc\nFileRefused: forged", "svc%0AFileRefused%3A%20forged"
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "c" * 40,
        "scip_commit_go_retry": json.dumps({weird: "a" * 40}),
    }
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "refusal_held", AsyncMock(return_value=run == "held"))
    monkeypatch.setattr(w, "_run_harness", _harness(f"done {token}\n"))
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=[weird]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[]))
    p1, p2 = _patched(_marked_repo(state), [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    if run == "held":
        line = f"{token}: delta refused at {'c' * 12}; {w.REFUSAL_HELD}"
    else:
        line = f"{token}: the harness wrote no delta for it"
        assert res.modules_skipped == [f"code-go: {line}"]
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.error.splitlines() == [f"TierDegraded: {line}"]
    assert w._refusal_cause(record) == []
    assert json.loads(state["scip_commit_go_retry"]) == {weird: "a" * 40}


@pytest.mark.asyncio
@pytest.mark.parametrize("left", ["failure marker", "nothing"])
async def test_a_full_run_owes_a_module_whose_output_line_was_cut(
    monkeypatch, tmp_path: Path, left: str
) -> None:
    """A full run's `lib` fails scip-go, and later output pushes its line out of the job's
    last MiB, all of the output the worker reads. From the `<name>.scip-go` marker the
    harness leaves, or with nothing of it left at all, `lib` fails the tier, runs again from
    the full run's base and has its files with rows marked, while `svc`'s delta applies and
    ends `svc`'s mark."""
    from server.code.app.index import scip_delta
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": "", "scip_stale:go:svc/a.go": "unbuilt:"}

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        if left == "failure marker":
            (out_dir / "lib.scip-go").touch()
        return _built(out_dir, head, modules, "done svc\n", holds=("svc/a.go",))

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(scip_delta, "uncovered_of", AsyncMock(return_value=set()))
    repo = _marked_repo(state)
    rows_behind_replica(repo, {"lib/a.go", "svc/a.go"})
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    why = "scip-go failed" if left == "failure marker" else "the harness wrote no delta for it"
    assert res.modules_skipped == [f"code-go: lib: {why}"] and res.modules_indexed == 1
    assert _marks(state) == {"scip_stale:go:lib/a.go": "unbuilt:", "scip_stale:go:svc/a.go": ""}
    assert json.loads(state["scip_commit_go_retry"]) == {"lib": ""}
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.failing and record.kind == "module" and f"lib: {why}" in record.error


@pytest.mark.asyncio
async def test_a_pass_that_builds_every_module_marks_nothing(monkeypatch, tmp_path: Path) -> None:
    state = {"git_head": "c" * 40, "scip_commit_go": "b" * 40}
    repo, _ = await _marking_pass(monkeypatch, tmp_path, state, "ok", {"svc/old.go"})
    assert not repo.set_states.await_count and not _marks(state)
    assert state["scip_commit_go"] == "c" * 40


@pytest.mark.asyncio
async def test_a_refused_retry_holds_its_own_run_not_the_window(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: svc: scip-go failed:", t0)
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "b" * 40,
        "scip_commit_go_retry": json.dumps({"svc": "a" * 40}),
        "tier_health:go": record.to_json(),
    }
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 10)
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        n = 5 if base == "a" * 40 else 0  # the retry's delta from `a` is over the node cap
        for m in modules:
            files = [{"path": f"{m}/z{i}.go", "symbols": [], "edges": []} for i in range(n)]
            (out_dir / f"{m}.json").write_text(
                json.dumps({"delta_version": 1, "commit": head, "files": files})
            )
        return Unmasked("".join(f"done {m}\n" for m in modules).encode())

    async def fake_apply(repo, org, ns, delta, **_):
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=0)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go"]))
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        refused = await w.run_pass()
    assert refused.errors and "FileRefused" in refused.errors[0]
    assert calls == [("a" * 40, "c" * 40, ["svc"])]
    # the same inputs: the retry's run is held, the window's runs and moves the watermark
    with p1, p2:
        held = await w.run_pass()
    assert held.skipped and not held.errors, held.errors
    assert calls[1:] == [("b" * 40, "c" * 40, ["lib"])]
    assert state["scip_commit_go"] == "c" * 40
    assert json.loads(state["scip_commit_go_retry"]) == {"svc": "a" * 40}
    assert tier_health.parse("go", state["tier_health:go"]).failing
    with p1, p2:
        await w.run_pass()  # nothing else to run: the retry stays held
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_two_refused_retries_are_both_held_and_the_window_runs(
    monkeypatch, tmp_path: Path
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: svc, api: scip-go failed:", t0)
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "b" * 40,
        "scip_commit_go_retry": json.dumps({"svc": "1" * 40, "api": "2" * 40}),
        "tier_health:go": record.to_json(),
    }
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 10)
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        n = 0 if base == "b" * 40 else 5  # both retries' deltas are over the node cap
        for m in modules:
            files = [{"path": f"{m}/z{i}.go", "symbols": [], "edges": []} for i in range(n)]
            (out_dir / f"{m}.json").write_text(
                json.dumps({"delta_version": 1, "commit": head, "files": files})
            )
        return Unmasked("".join(f"done {m}\n" for m in modules).encode())

    async def fake_apply(repo, org, ns, delta, **_):
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=0)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["api", "lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go"]))
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        first = await w.run_pass()  # the run from `1` is refused and held
    assert first.errors and "FileRefused" in first.errors[0]
    with p1, p2:
        second = await w.run_pass()  # it is skipped, the run from `2` is refused and held
    assert second.errors and "FileRefused" in second.errors[0]
    assert [c[0] for c in calls] == ["1" * 40, "2" * 40]
    with p1, p2:
        third = await w.run_pass()  # both are held: the window runs, the watermark moves
    assert third.skipped and not third.errors, third.errors
    assert calls[2:] == [("b" * 40, "c" * 40, ["lib"])]
    assert state["scip_commit_go"] == "c" * 40
    assert json.loads(state["scip_commit_go_retry"]) == {"svc": "1" * 40, "api": "2" * 40}
    assert tier_health.parse("go", state["tier_health:go"]).failing
    with p1, p2:
        await w.run_pass()  # nothing else to run: both stay held
    assert len(calls) == 3


# The window's module `lib` builds, fails, cannot fetch a dependency, or writes a delta
# over the node cap; the retry `svc` from `a` builds, or is held (its delta was refused).
_WINDOW_LOGS = {
    "ok": "done lib\n",
    "broken": "skip lib: scip-go failed: x\n",
    "unavailable": _PRIVATE.replace("svc", "lib") + "\n",
    "refused": "done lib\n",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("window", sorted(_WINDOW_LOGS))
async def test_a_held_retry_keeps_the_tier_failing_whatever_its_window_does(
    monkeypatch, tmp_path: Path, window: str, held: bool
) -> None:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: svc: scip-go failed:", t0)
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "b" * 40,
        "scip_commit_go_retry": json.dumps({"svc": "a" * 40}),
        "tier_health:go": record.to_json(),
    }
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 10)
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        log = ""
        for m in modules:
            over = (m == "svc" and held) or (m == "lib" and window == "refused")
            files = [{"path": f"{m}/z{i}.go", "symbols": [], "edges": []} for i in range(5)]
            line = _WINDOW_LOGS[window] if m == "lib" else "done svc\n"
            if line.startswith("done "):  # the harness writes no delta of a module it skips
                (out_dir / f"{m}.json").write_text(
                    json.dumps({"delta_version": 1, "commit": head, "files": files if over else []})
                )
            log += line
        return Unmasked(log.encode())

    async def fake_apply(repo, org, ns, delta, **_):
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=0)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go"]))
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    if held:
        with p1, p2:
            await w.run_pass()  # the retry's delta is refused: its run is held from now on
        assert calls == [("a" * 40, "c" * 40, ["svc"])]
    with p1, p2:
        await w.run_pass()
    record = tier_health.parse("go", state["tier_health:go"])
    alone = {"ok": "ok", "broken": "failing", "unavailable": "unavailable", "refused": "failing"}
    # a held module is still owed: no record of its pass reads as anything but failing
    assert record.state == ("failing" if held else alone[window])
    if held:
        assert json.loads(state["scip_commit_go_retry"])["svc"] == "a" * 40
    if held and window == "broken":
        assert "svc" in record.error and "lib" in record.error
        assert record.kind == "module"  # the broken module's line classifies the record
    # the cap is raised: the hold releases, and every module still owed runs again
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 1000)
    with p1, p2:
        await w.run_pass()
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.state == {**alone, "refused": "ok"}[window]
    owed = {"lib": "b" * 40} if window == "broken" else {}
    assert json.loads(state["scip_commit_go_retry"] or "{}") == owed
    assert state["scip_commit_go"] == "c" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize("cleared", ["ok", ""])
async def test_a_held_retry_fails_a_record_another_writer_cleared(
    monkeypatch, tmp_path: Path, cleared: str
) -> None:
    from server.code.domain.index import tier_health

    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "c" * 40,
        "scip_commit_go_retry": json.dumps({"svc": "a" * 40}),
    }
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 10)
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        for m in modules:
            files = [{"path": f"{m}/z{i}.go", "symbols": [], "edges": []} for i in range(5)]
            (out_dir / f"{m}.json").write_text(
                json.dumps({"delta_version": 1, "commit": head, "files": files})
            )
        return Unmasked("".join(f"done {m}\n" for m in modules).encode())

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[]))  # the held window
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        await w.run_pass()  # the retry's delta is refused: its run is held from now on
    # an older build's pass at this commit clears a refusal's record (or the entry was
    # not run and its record dropped); the retry key and the hold stand
    t1 = datetime(2026, 1, 2, tzinfo=UTC)
    state["tier_health:go"] = tier_health.recovered("go", t1).to_json() if cleared else ""
    with p1, p2:
        await w.run_pass()
    assert calls == [("a" * 40, "c" * 40, ["svc"])]  # held: no harness run
    record = tier_health.parse("go", state["tier_health:go"])
    assert record is not None and record.failing and "svc" in record.error
    # the refusal's own kind and its cap-raising fix, not the generic one
    assert record.kind == "file_refused" and "LOOM_CODE_SCIP_DELTA_FILE_MAX_MB" in record.fix


# The record a Go pass leaves, whatever record it finds. The window's module `lib` (from
# `b`) builds, fails, or cannot fetch a dependency; the retry `svc` (from `a`) is held for
# a refused delta or not owed; "healed" is a held pass whose retry of `lib` (from `b`)
# builds now. Each row: (lib's log, svc held, lib owed) -> (state, kind, modules named).
_LIB_LOGS = {
    "builds": "done lib\n",
    "broken": "skip lib: scip-go failed: x\n",
    "unreachable": _PRIVATE.replace("svc", "lib") + "\n",
}
_PASSES = {
    "builds": ("builds", False, False, ("ok", "", set())),
    "broken": ("broken", False, False, ("failing", "module", {"lib"})),
    "unreachable": (
        "unreachable",
        False,
        False,
        ("unavailable", "dependency_unavailable", {"lib"}),
    ),
    "held": ("builds", True, False, ("failing", "file_refused", {"svc"})),
    "held+broken": ("broken", True, False, ("failing", "module", {"lib", "svc"})),
    "held+unreachable": ("unreachable", True, False, ("failing", "file_refused", {"lib", "svc"})),
    "healed": ("builds", True, True, ("failing", "file_refused", {"svc"})),
}
_REFUSED = (
    "FileRefused: /w/scip_go_delta_x/svc.json holds 6 `{`/`[`/`,` bytes; max 5 "
    "(code_scip_delta_max_nodes)"
)


def _stored(kind: str) -> str:
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    if kind == "ok":
        return tier_health.recovered("go", t0).to_json()
    if kind == "module":
        return tier_health.failed(
            None, "go", "TierDegraded: lib: scip-go failed: old", t0
        ).to_json()
    if kind == "unavailable":
        error = _PRIVATE.replace("svc", "lib").removeprefix("skip ")
        return tier_health.unavailable(None, "go", error, t0).to_json()
    if kind == "file_refused":
        return tier_health.failed(None, "go", _REFUSED, t0).to_json()
    return ""


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["none", "ok", "module", "unavailable", "file_refused"])
@pytest.mark.parametrize("this_pass", sorted(_PASSES))
async def test_a_pass_writes_the_record_its_own_modules_give_whatever_was_stored(
    monkeypatch, tmp_path: Path, stored: str, this_pass: str
) -> None:
    from server.code.app.index.compiler_tier import _refusal_hold
    from server.code.app.index.delta_file import delta_caps
    from server.code.domain.index import tier_health

    lib_log, svc_held, lib_owed, (state_after, kind, named) = _PASSES[this_pass]
    owed = {"svc": "a" * 40} if svc_held else {}
    if lib_owed:
        owed["lib"] = "b" * 40
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "b" * 40,
        "scip_commit_go_retry": json.dumps(owed) if owed else "",
        "tier_health:go": _stored(stored),
    }
    if svc_held:
        hold = _refusal_hold("a" * 40, "c" * 40, delta_caps(), w._delta_shape(_Cfg()))
        state["scip_commit_go_refused"] = json.dumps([hold])
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        log = ""
        for m in modules or ["lib", "svc"]:
            line = _LIB_LOGS[lib_log] if m == "lib" else "done svc\n"
            if line.startswith("done"):
                (out_dir / f"{m}.json").write_text(
                    json.dumps({"delta_version": 1, "commit": head, "files": []})
                )
            log += line
        return Unmasked(log.encode())

    async def fake_apply(repo, org, ns, delta, **_):
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=0)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go"]))
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert not res.errors, res.errors
    assert ("a" * 40, "c" * 40, ["svc"]) not in calls  # a held run never runs
    # an ok pass over no record writes none: it reads as ok
    record = tier_health.parse("go", state["tier_health:go"]) or tier_health.TierHealth("go")
    assert (record.state, record.kind) == (state_after, kind)
    # the record names exactly this pass's modules: held, broken and unreachable alike
    assert {m for m in ("lib", "svc") if m in record.error} == named
    if kind == "module":
        assert record.fix == tier_health.fix_for("module", "")
        if svc_held and stored == "file_refused":
            # the refusal's own line stays beside the module failure, for the pass after
            assert _REFUSED in record.error
    elif kind == "dependency_unavailable":
        assert "LOOM_CODE_SCIP_GO_PRIVATE" in record.fix
    elif kind == "file_refused":
        # the cap to raise: the one the refusal named, while its record names it
        assert "LOOM_CODE_SCIP_DELTA_MAX_NODES" in record.fix
        if stored == "file_refused":
            assert record.fix == tier_health.fix_for("file_refused", _REFUSED)
    else:
        assert record.fix == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["none", "ok", "module", "unavailable", "file_refused"])
@pytest.mark.parametrize("watermark", ["b", ""])
async def test_a_pass_held_whole_writes_the_holds_record_whatever_was_stored(
    monkeypatch, tmp_path: Path, stored: str, watermark: str
) -> None:
    from server.code.app.index.compiler_tier import _refusal_hold
    from server.code.app.index.delta_file import delta_caps
    from server.code.domain.index import tier_health

    base = watermark * 40
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": base,
        "scip_commit_go_retry": "",
        "tier_health:go": _stored(stored),
    }
    # a `module` record no retry key names clears the watermark: the full run is held
    held_base = "" if stored == "module" else base
    hold = _refusal_hold(held_base, "c" * 40, delta_caps(), w._delta_shape(_Cfg()))
    state["scip_commit_go_refused"] = json.dumps([hold])
    harness = AsyncMock()
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", harness)
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    for _ in range(2):  # the second pass finds the record it wrote and keeps it
        with p1, p2:
            res = await w.run_pass()
        assert not res.errors, res.errors
    harness.assert_not_called()
    record = tier_health.parse("go", state["tier_health:go"])
    assert record is not None
    assert (record.state, record.kind) == ("failing", "file_refused"), record
    assert "LOOM_CODE_SCIP_DELTA_MAX_NODES" in record.fix
    if stored == "file_refused":
        assert record.fix == tier_health.fix_for("file_refused", _REFUSED)
    assert state["scip_commit_go"] == held_base


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["file_refused", "module"])
async def test_the_refusals_cap_line_survives_a_module_failing_then_building_beside_a_hold(
    monkeypatch, tmp_path: Path, stored: str
) -> None:
    """A held run keeps the refusal's own line whatever kind its record reads: a module
    that fails beside the hold, fails again, builds, and the hold goes on."""
    from server.code.app.index.compiler_tier import _refusal_hold
    from server.code.app.index.delta_file import delta_caps
    from server.code.domain.index import tier_health

    stored_json = _stored("file_refused")
    if stored == "module":
        # the record a held pass with a broken module wrote: kind `module`, line kept
        stored_json = tier_health.failed(
            None,
            "go",
            f"svc: delta refused\nlib: scip-go failed: old\n{_REFUSED}",
            datetime(2026, 1, 1, tzinfo=UTC),
            kind="module",
        ).to_json()
    hold = _refusal_hold("a" * 40, "c" * 40, delta_caps(), w._delta_shape(_Cfg()))
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "b" * 40,
        "scip_commit_go_retry": json.dumps({"svc": "a" * 40}),
        "scip_commit_go_refused": json.dumps([hold]),
        "tier_health:go": stored_json,
    }
    log = [_LIB_LOGS["broken"]]

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        for m in modules:
            if log[0].startswith("done") or m != "lib":
                (out_dir / f"{m}.json").write_text(
                    json.dumps({"delta_version": 1, "commit": head, "files": []})
                )
        return Unmasked((log[0] if "lib" in modules else "done svc\n").encode())

    async def fake_apply(repo, org, ns, delta, **_):
        from server.code.app.index.scip_delta import ScipApplyStats

        return ScipApplyStats(files=0)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go"]))
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", fake_apply)
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    # lib fails, fails again, builds, and the hold stands for one more pass
    for logs, kind in (
        ("broken", "module"),
        ("broken", "module"),
        ("builds", "file_refused"),
        ("builds", "file_refused"),
    ):
        log[0] = _LIB_LOGS[logs]
        with p1, p2:
            res = await w.run_pass()
        assert not res.errors, res.errors
        record = tier_health.parse("go", state["tier_health:go"])
        assert record is not None and record.kind == kind, (logs, record)
        assert _REFUSED in record.error, (logs, record.error)
    assert record.fix == tier_health.fix_for("file_refused", _REFUSED)


@pytest.mark.asyncio
async def test_a_held_pass_keeps_the_refusal_s_line_a_replica_behind_the_record_s_write_hides(
    monkeypatch, tmp_path: Path
) -> None:
    """A held run's record keeps the line of the refusal that holds it, which only the
    record the refusal left holds: the pass takes that line, and whether it writes a
    record at all, from the one it reads (`_record_pass`), so it reads that as the newest
    any replica holds. A read that missed it would write the hold's record without the
    cap to raise."""
    from server.code.app.index.compiler_tier import _refusal_hold
    from server.code.app.index.delta_file import delta_caps
    from server.code.app.index.scip_delta import ScipApplyStats
    from server.code.domain.index import tier_health

    hold = _refusal_hold("a" * 40, "c" * 40, delta_caps(), w._delta_shape(_Cfg()))
    state = {
        "git_head": "c" * 40,
        "scip_commit_go": "b" * 40,
        "scip_commit_go_retry": json.dumps({"svc": "a" * 40}),
        "scip_commit_go_refused": json.dumps([hold]),
        "tier_health:go": _stored("file_refused"),
    }
    repo = _stateful_repo(state)
    _behind(repo, "tier_health:go")
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", _harness("done lib\n"))
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go"]))
    monkeypatch.setattr(
        "server.code.app.index.scip_delta.apply_delta", AsyncMock(return_value=ScipApplyStats())
    )
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert not res.errors, res.errors
    record = tier_health.parse("go", state["tier_health:go"])
    assert record is not None and record.kind == "file_refused", record
    assert _REFUSED in record.error, record.error
    assert record.fix == tier_health.fix_for("file_refused", _REFUSED)


_WITHHELD = b"output withheld: a forwarded value is too short to mask reliably"


def _printed(log: str, hide: str) -> Unmasked:
    """The harness's output as a job that forwards a value gives it."""
    if hide == "withheld":  # a 1-2 byte value withholds the whole output
        return Unmasked(log.encode(), withheld=_WITHHELD)
    return Unmasked.masking(log.encode(), [hide.encode()], b"<forwarded-value>")


@pytest.mark.asyncio
@pytest.mark.parametrize("hide", ["mod", "private", "lib", "withheld"])
async def test_the_retry_map_and_the_kind_come_from_the_lines_as_printed(
    monkeypatch, tmp_path: Path, hide: str
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": "a" * 40}
    logs = {"lib": "skip lib: scip-go failed: x\n", "svc": f"{_PRIVATE}\n"}

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        return _printed("".join(logs[m] for m in modules), hide)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go", "svc/a.go"]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        res = await w.run_pass()  # `lib` will not build, `svc` cannot fetch a dependency
    # the real dirs, and the unreachable one is owed beside the broken one
    assert json.loads(state["scip_commit_go_retry"]) == {"lib": "a" * 40, "svc": "a" * 40}
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.failing and record.kind == "module"
    # what is stored and shown is masked, or withheld whole
    shown = record.error + "".join(res.modules_skipped)
    if hide == "withheld":
        assert "scip-go" not in shown and _WITHHELD.decode() in shown
    else:
        assert hide not in shown and "<forwarded-value>" in shown


@pytest.mark.asyncio
@pytest.mark.parametrize("hide", ["mod", "private", "withheld"])
async def test_a_module_that_cannot_be_fetched_stays_a_note_when_a_value_overlaps_its_line(
    monkeypatch, tmp_path: Path, hide: str
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": "a" * 40}

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        return _printed(f"{_PRIVATE}\n", hide)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["svc/a.go"]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        await w.run_pass()
    record = tier_health.parse("go", state["tier_health:go"])
    assert record.state == "unavailable"  # the kind is read as printed, not from the mask
    assert not state.get("scip_commit_go_retry")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["../x", "/etc/cron.d", "other"])
async def test_the_retry_map_admits_only_the_modules_this_run_selected(
    monkeypatch, tmp_path: Path, name: str
) -> None:
    from server.code.domain.index import tier_health

    state = {"git_head": "b" * 40, "scip_commit_go": "a" * 40}
    calls: list[tuple[str, str, list[str]]] = []
    # the output also names a module that was not selected, as a broken one and as one
    # whose dependency cannot be fetched
    extra = f"skip {name}: scip-go failed: x\n{_PRIVATE.replace('svc', name)}\n"
    logs = {"lib": "skip lib: scip-go failed: x\n", "svc": f"{_PRIVATE}\n"}

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        return Unmasked(("".join(logs[m] for m in modules) + extra).encode())

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go", "svc/a.go"]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        await w.run_pass()
    # only the selected modules are owed, from the base they ran at
    assert json.loads(state["scip_commit_go_retry"]) == {"lib": "a" * 40, "svc": "a" * 40}
    assert name not in state["scip_commit_go_retry"]
    # the lines are still reported
    assert tier_health.parse("go", state["tier_health:go"]).failing
    with p1, p2:
        await w.run_pass()  # no new commit: the next pass builds what the map names
    assert [modules for _, _, modules in calls] == [["lib", "svc"], ["lib", "svc"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("owed", [{"../x": "a" * 40, "lib": "a" * 40}, {"../x": "a" * 40}])
async def test_a_stored_retry_map_keeps_only_the_modules_of_the_checkout(
    monkeypatch, tmp_path: Path, owed: dict[str, str]
) -> None:
    # a build that ran beside this one can have stored a name that is no module
    state = {
        "git_head": "b" * 40,
        "scip_commit_go": "a" * 40,
        "scip_commit_go_retry": json.dumps(owed),
    }
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        return Unmasked(b"done\n")

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        await w.run_pass()
    # the harness is never asked for `../x`, and the map is rewritten without it
    assert calls == ([("a" * 40, "b" * 40, ["lib"])] if "lib" in owed else [])
    assert "../x" not in state["scip_commit_go_retry"]
    assert state["scip_commit_go"] == "b" * 40


@pytest.mark.asyncio
async def test_a_stored_retry_map_names_the_root_module_as_a_dot(
    monkeypatch, tmp_path: Path
) -> None:
    state = {
        "git_head": "b" * 40,
        "scip_commit_go": "a" * 40,
        "scip_commit_go_retry": json.dumps({".": "a" * 40}),
    }
    calls: list[tuple[str, str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, head, modules))
        return Unmasked(b"done\n")

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=[""]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        await w.run_pass()
    assert calls == [("a" * 40, "b" * 40, ["."])]


_B, _T = "b" * 40, "t" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("commit", "detail", "rows", "facts"),
    [
        (_B, "batch-1", ["a/x.go"], (True, True)),
        (_B, "batch-1", [], (True, False)),
        (_B, "", ["a/x.go"], (False, False)),  # a native write
        # a native pass's move names its apply, no batch (`entry_lock.pass_move_detail`)
        (_B, '{"batch":"pass:' + _B + '","digest":""}', ["a/x.go"], (False, False)),
        ("", "base unknown", ["a/x.go"], (False, False)),  # cleared
        ("", "", ["a/x.go"], (False, False)),  # no row
    ],
    ids=["upload-written-after", "upload", "native", "native-move", "cleared", "none"],
)
async def test_only_a_batch_s_watermark_reads_as_an_upload_s(
    commit: str, detail: str, rows: list[str], facts: tuple[bool, bool]
) -> None:
    """The pass judges the watermark row it read before it built (`read_watermark`) and
    reads it no second time, which another replica could answer from before the batch."""
    from server.code.app.index.compiler_tier import Watermark

    repo = AsyncMock()

    async def written_after(org, ns, key, tier, *, limit: int) -> list[str]:
        assert (org, ns, key, tier, limit) == ("org", "code-go", w.WATERMARK, "go", 1)
        return rows

    repo.paths_written_after.side_effect = written_after
    assert await w._uploaded(repo, _Cfg(), Watermark(commit, 7, detail)) == facts
    repo.get_state_entry.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "written", "runs"),
    [
        (_B, False, []),  # current, nothing written since the batch: left as it is
        (_B, True, [("--full", [])]),
        (_T, False, [("--full", [])]),  # the branch moved past the batch
    ],
    ids=["current", "current-written", "moved"],
)
@pytest.mark.parametrize("unnamed_failure", [False, True], ids=["", "unnamed-failure"])
async def test_a_native_pass_after_an_upload_s_batch_indexes_every_module(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    target: str,
    written: bool,
    runs: list[Any],
    unnamed_failure: bool,
) -> None:
    """The batch held only the modules its producer built, so no window from its commit
    can vouch for the others. A module failure the upload recorded with
    no module named runs every module too, and still retires the window's deletions."""
    from server.code.app.index.scip_delta import ScipApplyStats

    if unnamed_failure:
        runs = [("--full", [])]
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "_unnamed_module_failure", AsyncMock(return_value=unnamed_failure))
    state = {"git_head": target, w.WATERMARK: _B}
    repo = _stateful_repo(state, details={w.WATERMARK: "batch-1"})
    repo.paths_written_after.return_value = ["a/x.go"] if written else []
    built: list[tuple[str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        built.append((base, modules))
        return _built(out_dir, head, modules, "done a\n")

    async def changed(co, base, head, *, deleted_only: bool = False) -> list[str]:
        assert (base, head, deleted_only) == (_B, _T, True)  # only the window's deletions
        return ["a/gone.go", "a/README.md"]

    applied = AsyncMock(return_value=ScipApplyStats())
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["a"]))
    monkeypatch.setattr(w, "_changed_paths", changed)
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", applied)
    await w._run_repo(repo, _Cfg(git_branch=""), w.CodeScipGoDeltaResult())
    assert built == runs
    assert state[w.WATERMARK] == (_B if not runs else target)
    assert repo.details[w.WATERMARK] == ("batch-1" if not runs else "")
    # the full run past the batch still retires the files the window deletes
    deletions = [c.args[3].deleted_files for c in applied.await_args_list]
    assert [d for d in deletions if d] == ([["a/gone.go"]] if target == _T else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", ["batch-1", ""], ids=["upload", "native"])
async def test_a_pass_that_stops_after_clearing_the_watermark_still_owes_its_deletions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, detail: str
) -> None:
    """A module failure that no retry key names clears the watermark, an upload's or a
    native pass's, before the full run, and the commit it clears is kept first: a full Go
    run lists no deletion. A pass that stops before it retires that window's deletions
    (here the fetch fails, which also replaces the module record) leaves them to the next
    pass, which runs in full from the cleared watermark and retires them."""
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: a: scip-go failed:", t0)
    state = {"git_head": _T, w.WATERMARK: _B, "tier_health:go": record.to_json()}
    repo = _stateful_repo(state, details={w.WATERMARK: detail})
    repo.paths_written_after.return_value = []
    built: list[tuple[str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        built.append((base, modules))
        return Unmasked(b"done a\n")

    async def changed(co, base, head, *, deleted_only: bool = False) -> list[str]:
        assert (base, head, deleted_only) == (_B, _T, True)  # only the cleared window
        return ["a/gone.go"]

    applied = AsyncMock()
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock(side_effect=[RuntimeError("fetch failed"), None, None]))
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["a"]))
    monkeypatch.setattr(w, "_changed_paths", changed)
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", applied)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        first = await w.run_pass()
    assert first.errors and state[w.WATERMARK] == "" and not built
    assert repo.writes.index(w.DELETED_SINCE) < repo.writes.index(w.WATERMARK)
    with p1, p2:
        second = await w.run_pass()
    assert not second.errors, second.errors
    assert built == [("--full", [])]
    assert [c.args[3].deleted_files for c in applied.await_args_list] == [["a/gone.go"]]
    assert state[w.WATERMARK] == _T and state[w.DELETED_SINCE] == ""


@pytest.mark.asyncio
async def test_a_full_run_that_stops_after_retiring_still_owes_the_deletions_to_its_next_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The kept commit stays until the watermark moves: a full run that builds, retires the
    window's deletions after its build and then stops (here its watermark write times out)
    leaves it, so the next pass, at a target the branch moved to since, retires the
    deletions from that commit to the new target, a file deleted after the first pass's
    target included."""
    from server.code.domain.index import tier_health

    t1, t2 = "1" * 40, "2" * 40
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: a: scip-go failed:", t0)
    state = {"git_head": t1, w.WATERMARK: _B, "tier_health:go": record.to_json()}
    repo = _stateful_repo(state)
    repo.paths_written_after.return_value = []
    windows: list[tuple[str, str]] = []
    set_state = repo.set_state.side_effect

    async def stops_at_the_move(org, ns, key, value, *a, **kw):
        if (key, value) == (w.WATERMARK, t1):
            raise TimeoutError("insert timed out")
        await set_state(org, ns, key, value, *a, **kw)

    repo.set_state.side_effect = stops_at_the_move

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        return Unmasked(b"done a\n")

    async def changed(co, base, head, *, deleted_only: bool = False) -> list[str]:
        assert deleted_only
        windows.append((base, head))
        return ["a/gone.go"]

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["a"]))
    monkeypatch.setattr(w, "_changed_paths", changed)
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", AsyncMock())
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        first = await w.run_pass()
    assert first.errors and state[w.WATERMARK] == ""
    assert json.loads(state[w.DELETED_SINCE]) == [_B]  # retired once, still kept
    state["git_head"] = t2
    with p1, p2:
        second = await w.run_pass()
    assert not second.errors, second.errors
    assert windows == [(_B, t1), (_B, t2)]
    assert state[w.WATERMARK] == t2 and state[w.DELETED_SINCE] == ""


@pytest.mark.asyncio
async def test_a_go_pass_that_owes_deletions_claims_its_tiers_rows_only_after_its_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The pass retires the owed window's deletions after it built: while it builds, a Go
    batch of the entry can apply (`entry_lock.batch_held`); from its claim after the build
    (the end of the module's unbuilt marks, as its harness writes no delta) to its move, a
    batch is held."""
    from server.code.app.index import entry_lock
    from server.code.domain.index import tier_health

    t1 = "1" * 40
    record = tier_health.failed(None, "go", "TierDegraded: a: scip-go failed:", datetime.now(UTC))
    state = {"git_head": t1, w.WATERMARK: _B, "tier_health:go": record.to_json()}
    repo = _stateful_repo(state)
    repo.paths_written_after.return_value = []
    seen: list[tuple[str, bool]] = []

    async def a_batch_applies(step: str) -> None:
        try:
            async with entry_lock.batch_held("go", "org", "code-go"):
                seen.append((step, True))
        except entry_lock.EntryLockHeld:
            seen.append((step, False))

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        await a_batch_applies("build")
        return Unmasked(b"done a\n")

    async def apply_delta(repo, org, ns, delta, *, tier):
        await entry_lock.claim_tier_rows(repo, org, ns)
        await a_batch_applies("deletions" if delta.deleted_files else "apply")

    async def changed(co, base, head, *, deleted_only: bool = False) -> list[str]:
        return ["a/gone.go"]

    set_state = repo.set_state.side_effect

    async def moved(org, ns, key, value, *a, **kw):
        if key == w.WATERMARK and value:
            await a_batch_applies("move")
        await set_state(org, ns, key, value, *a, **kw)

    repo.set_state.side_effect = moved
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["a"]))
    monkeypatch.setattr(w, "_changed_paths", changed)
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", apply_delta)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        result = await w.run_pass()
    assert not result.errors, result.errors
    assert seen == [("build", True), ("deletions", False), ("move", False)]
    await a_batch_applies("after")
    assert seen[-1] == ("after", True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["no Go change", "module failed", "module built", "superseded", "superseded in build"],
)
async def test_a_go_pass_that_applies_nothing_claims_its_tiers_rows_before_its_marks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    """A window that changes no Go file, whose only module fails to build, or whose module
    builds an empty delta (the changed file it answers for holds no compiler row, so the
    delta marks none) applies nothing, but the pass still writes and ends marks
    (`_mark_unbuilt`, `mark_uncovered`, and once its move lands `_end_unbuilt`): it claims
    the tier's rows first, so a batch of the entry waits from there to its last mark, and
    a batch that moved the
    watermark after the pass read it, before the window's read or during the build,
    supersedes the pass, which then changes no mark and keeps that watermark."""
    from server.code.app.index import entry_lock, scip_delta

    state = {"git_head": _T, w.WATERMARK: _B}
    repo = _stateful_repo(state)
    versions = {w.WATERMARK: 1}
    read_entry = repo.get_state_entry.side_effect

    async def get_state_entry(org, ns, key):
        entry = await read_entry(org, ns, key)
        return entry and {**entry, "version": versions.get(key, 0)}

    repo.get_state_entry.side_effect = get_state_entry
    built = case in ("module built", "superseded in build")
    rows_behind_replica(repo, {"a/x.go"})

    async def stale_marks(org, ns, tier, *, value=None, **_):
        # the module's unbuilt mark from the window's base, which its build ends
        return {"a/x.go"} if built and value is not None else set()

    repo.scip_stale_marks.side_effect = stale_marks
    repo.scip_revision_marks.return_value = {}
    seen: list[tuple[str, bool]] = []

    async def a_batch_applies(step: str) -> None:
        try:
            async with entry_lock.batch_held("go", "org", "code-go"):
                seen.append((step, True))
        except entry_lock.EntryLockHeld:
            seen.append((step, False))

    async def changed(co, base, head, *, deleted_only: bool = False) -> list[str]:
        if case == "superseded":
            versions[w.WATERMARK] = 2  # a batch published while the pass read the window
        path = {"module failed": "a/x.go"}.get(case, "a/y.go" if built else "README.md")
        return [] if deleted_only else [path]

    async def harness(co, base, head, out_dir, modules, cfg):
        if case == "superseded in build":
            versions[w.WATERMARK] = 2  # a batch published while the pass built
        log = "done a\n" if built else "skip a: scip-go failed: exit 1\n"
        return _built(out_dir, head, modules, log)

    async def marks(repo_, org, ns, tier, commit, **_):
        await a_batch_applies("move's marks")

    async def set_states(org, ns, rows):
        await a_batch_applies("ended marks" if built else "unbuilt marks")

    repo.set_states.side_effect = set_states
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["a"]))
    monkeypatch.setattr(w, "_changed_paths", changed)
    monkeypatch.setattr(scip_delta, "mark_uncovered", marks)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        result = await w.run_pass()
    assert not result.errors, result.errors
    if case.startswith("superseded"):
        assert seen == [] and state[w.WATERMARK] == _B
        assert result.skipped and "moved while the pass built" in result.skipped[0]
    else:
        first = [("unbuilt marks", False)] if case == "module failed" else []
        last = [("ended marks", False)] if case == "module built" else []
        assert seen == [*first, ("move's marks", False), *last] and state[w.WATERMARK] == _T
    await a_batch_applies("after")
    assert seen[-1] == ("after", True)


@pytest.mark.asyncio
async def test_a_retry_from_a_full_run_retires_the_window_s_deletions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`svc` failed in a full run, so it runs again from `""`, in full, which lists no
    deletion, and no window of the pass names it. The branch has since deleted
    `svc/old.go`: the window from the watermark is owed, as an upload's is, and the pass
    retires it before the watermark moves past it."""
    from server.code.app.index.scip_delta import ScipApplyStats

    _host(monkeypatch, tmp_path)
    state = {"git_head": _T, w.WATERMARK: _B, w.RETRY: json.dumps({"svc": ""})}
    repo = _stateful_repo(state)
    repo.paths_written_after.return_value = []
    harness = _harness("done svc\n")
    applied = AsyncMock(return_value=ScipApplyStats())
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["svc/old.go"]))
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", applied)
    await w._run_repo(repo, _Cfg(git_branch=""), w.CodeScipGoDeltaResult())
    assert [c.args[1:3] for c in harness.await_args_list] == [("--full", _T)]
    deletions = [c.args[3].deleted_files for c in applied.await_args_list]
    assert [d for d in deletions if d] == [["svc/old.go"]]
    assert state[w.WATERMARK] == _T and state[w.DELETED_SINCE] == "" and state[w.RETRY] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", ["batch-2", ""], ids=["upload", "native"])
async def test_a_watermark_written_after_a_clear_still_retires_the_kept_deletions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, detail: str
) -> None:
    """A writer can set the watermark again while a cleared one still owes the deletions
    since its commit (`DELETED_SINCE`): a batch, or a build one release behind that runs in
    full from the cleared watermark and lists none. The next pass that moves the watermark
    retires the window from each kept commit, and from the batch's in its full run, and
    then no pass owes them."""
    from server.code.app.index.scip_delta import ScipApplyStats

    older = "o" * 40
    _host(monkeypatch, tmp_path)
    state = {"git_head": _T, w.WATERMARK: _B, w.DELETED_SINCE: json.dumps([older])}
    repo = _stateful_repo(state, details={w.WATERMARK: detail})
    repo.paths_written_after.return_value = []
    windows: list[tuple[str, str]] = []

    async def changed(co, base, head, *, deleted_only: bool = False) -> list[str]:
        if not deleted_only:  # the native watermark's window
            assert (base, head) == (_B, _T)
            return ["a/x.go"]
        windows.append((base, head))
        return [f"a/gone-{base[0]}.go"]

    applied = AsyncMock(return_value=ScipApplyStats())
    monkeypatch.setattr(w, "_unnamed_module_failure", AsyncMock(return_value=False))
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", _harness("done a\n", holds=("a/x.go",)))
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["a"]))
    monkeypatch.setattr(w, "_changed_paths", changed)
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", applied)
    await w._run_repo(repo, _Cfg(git_branch=""), w.CodeScipGoDeltaResult())
    retired = [(_B, _T), (older, _T)] if detail else [(older, _T)]
    assert sorted(windows) == retired
    deletions = sorted(p for c in applied.await_args_list for p in c.args[3].deleted_files)
    assert deletions == [f"a/gone-{base[0]}.go" for base, _ in retired]
    assert state[w.DELETED_SINCE] == "" and state[w.WATERMARK] == _T


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", ["batch-2", ""], ids=["upload", "native"])
async def test_a_watermark_set_to_the_target_after_a_clear_still_retires_the_kept_deletions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, detail: str
) -> None:
    """A pass clears the watermark for a module failure and stops. Then a batch, or a build
    one release behind that runs in full and clears the failure, sets it to the branch
    head. The next pass finds the tier current and builds nothing, and it still retires
    the deletions since the cleared commit before it reads current, leaving the watermark
    as that writer set it."""
    from server.code.domain.index import tier_health

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    record = tier_health.failed(None, "go", "TierDegraded: a: scip-go failed:", t0)
    state = {"git_head": _T, w.WATERMARK: _B, "tier_health:go": record.to_json()}
    repo = _stateful_repo(state)
    repo.paths_written_after.return_value = []
    windows: list[tuple[str, str]] = []

    async def changed(co, base, head, *, deleted_only: bool = False) -> list[str]:
        assert deleted_only
        windows.append((base, head))
        return ["a/gone.go"]

    applied, harness = AsyncMock(), AsyncMock()
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock(side_effect=[RuntimeError("fetch failed"), None, None]))
    monkeypatch.setattr(w, "_run_harness", harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["a"]))
    monkeypatch.setattr(w, "_changed_paths", changed)
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", applied)
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        first = await w.run_pass()
    assert first.errors and state[w.WATERMARK] == ""
    assert json.loads(state[w.DELETED_SINCE]) == [_B]
    state[w.WATERMARK], repo.details[w.WATERMARK] = _T, detail
    state["tier_health:go"] = tier_health.recovered("go", t0).to_json()
    with p1, p2:
        second = await w.run_pass()
    assert not second.errors and not second.skipped, (second.errors, second.skipped)
    harness.assert_not_awaited()
    assert windows == [(_B, _T)]
    assert [c.args[3].deleted_files for c in applied.await_args_list] == [["a/gone.go"]]
    assert state[w.DELETED_SINCE] == ""
    assert (state[w.WATERMARK], repo.details[w.WATERMARK]) == (_T, detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("other", [False, True], ids=["target-rows", "another-commit"])
async def test_a_current_pass_moves_its_native_watermarks_stamp_past_the_targets_rows(
    monkeypatch: pytest.MonkeyPatch, other: bool
) -> None:
    """A pass that finds the tier current at the target, on a watermark no batch wrote,
    moves its stamp to the pass's own start when every Go row newer than it was indexed
    at the target (`restamp_current`); a newer row of another commit keeps it."""
    stamp, old = datetime(2026, 1, 1, 12, 0, 0), datetime(2026, 1, 1, 11, 0, 0)
    state = {"git_head": _T, w.WATERMARK: _T}
    repo = _stateful_repo(state)
    repo.stamps[w.WATERMARK] = old

    async def written_after(*a: Any, limit: int, other_than: str = "", **kw: Any) -> list[str]:
        assert a[2:] == (w.WATERMARK, w.PRODUCER)
        return ["a/x.go"] if other or not other_than else []

    repo.paths_written_after.side_effect = written_after
    monkeypatch.setattr(w, "target_stamp", lambda: stamp)
    monkeypatch.setattr(w, "_kept_when_nothing_built", AsyncMock(return_value=False))
    await w._run_repo(repo, _Cfg(git_branch=""), w.CodeScipGoDeltaResult())
    assert (state[w.WATERMARK], repo.details.get(w.WATERMARK, "")) == (_T, "")
    assert repo.stamps[w.WATERMARK] == (old if other else stamp)


@pytest.mark.asyncio
async def test_a_current_tier_on_a_host_without_the_clone_keeps_the_owed_deletions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The retire reads the window in the checkout, fetched from the bare clone: a host
    without the clone skips the entry and keeps the key."""
    state = {"git_head": _T, w.WATERMARK: _T, w.DELETED_SINCE: json.dumps([_B])}
    repo = _stateful_repo(state)
    repo.paths_written_after.return_value = []
    monkeypatch.setattr(w.settings, "code_scip_checkout_dir", str(tmp_path / "absent"))
    monkeypatch.setattr(w.settings, "code_git_dir", str(tmp_path / "absent.git"))
    applied = AsyncMock()
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", applied)
    result = w.CodeScipGoDeltaResult()
    assert await w._run_repo(repo, _Cfg(git_branch=""), result) is False
    (skip,) = result.skipped
    assert skip.startswith("code-go: bare clone missing at")
    assert json.loads(state[w.DELETED_SINCE]) == [_B]
    applied.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_current_tier_whose_retire_fails_keeps_the_owed_deletions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The key is emptied after the retire: a retire that fails leaves it, and the
    watermark, for the next pass to retire again."""
    state = {"git_head": _T, w.WATERMARK: _T, w.DELETED_SINCE: json.dumps([_B])}
    repo = _stateful_repo(state)
    repo.paths_written_after.return_value = []
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["a/gone.go"]))
    monkeypatch.setattr(
        "server.code.app.index.scip_delta.apply_delta",
        AsyncMock(side_effect=RuntimeError("apply failed")),
    )
    with pytest.raises(RuntimeError, match="apply failed"):
        await w._run_repo(repo, _Cfg(git_branch=""), w.CodeScipGoDeltaResult())
    assert json.loads(state[w.DELETED_SINCE]) == [_B] and state[w.WATERMARK] == _T
    assert repo.writes == []


@pytest.mark.asyncio
async def test_an_upload_s_window_the_bare_clone_cannot_read_stays_owed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The bare clone holds the target but not the upload's commit (a shallow mirror), so
    the pass cannot list the window's deletions: the commit is kept in `DELETED_SINCE`
    before the watermark moves past it, and a pass whose clone holds it retires the
    window and empties the key."""
    from server.code.app.index.scip_delta import ScipApplyStats

    _host(monkeypatch, tmp_path)
    state = {"git_head": _T, w.WATERMARK: _B}
    repo = _stateful_repo(state, details={w.WATERMARK: "batch-1"})
    repo.paths_written_after.return_value = []
    holds_base = False

    async def changed(co, base, head, *, deleted_only: bool = False) -> list[str]:
        assert (base, head, deleted_only) == (_B, _T, True)
        if not holds_base:
            raise w.BaseUnknown("shallow")
        return ["a/gone.go"]

    applied = AsyncMock(return_value=ScipApplyStats())
    monkeypatch.setattr(w, "_unnamed_module_failure", AsyncMock(return_value=False))
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", _harness("done a\n"))
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["a"]))
    monkeypatch.setattr(w, "_changed_paths", changed)
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", applied)
    await w._run_repo(repo, _Cfg(git_branch=""), w.CodeScipGoDeltaResult())
    assert state[w.WATERMARK] == _T and json.loads(state[w.DELETED_SINCE]) == [_B]
    assert repo.writes.index(w.DELETED_SINCE) < repo.writes.index(w.WATERMARK)
    # the full run's delta lists no deletion
    assert [c.args[3].deleted_files for c in applied.await_args_list] == [[]]
    applied.reset_mock()
    holds_base, repo.details[w.WATERMARK] = True, ""
    state["git_head"] = _T  # the tier is current: the owed window is all that is left
    await w._run_repo(repo, _Cfg(git_branch=""), w.CodeScipGoDeltaResult())
    assert [c.args[3].deleted_files for c in applied.await_args_list] == [["a/gone.go"]]
    assert state[w.DELETED_SINCE] == "" and state[w.WATERMARK] == _T


@pytest.mark.asyncio
async def test_an_upload_s_window_stays_owed_when_the_pass_stops_after_a_batch_moved_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The pass builds from an upload's watermark at `_B`, whose window's deletions it
    retires after its build. While it builds, the next batch moves the watermark to `b2`,
    then the build fails: the key already holds `_B`, so the next pass, which reads `b2`,
    still retires `_B`'s window."""
    b2 = "2" * 40
    _host(monkeypatch, tmp_path)
    state = {"git_head": _T, w.WATERMARK: _B}
    repo = _stateful_repo(state, details={w.WATERMARK: "batch-1"})
    repo.paths_written_after.return_value = []

    async def build_meets_a_batch(*_: Any) -> Unmasked:
        await repo.set_state("org", "code-go", w.WATERMARK, b2, "batch-2")
        raise RuntimeError("scip-go failed")

    monkeypatch.setattr(w, "_unnamed_module_failure", AsyncMock(return_value=False))
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", build_meets_a_batch)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["a"]))
    with pytest.raises(RuntimeError):
        await w._run_repo(repo, _Cfg(git_branch=""), w.CodeScipGoDeltaResult())
    assert state[w.WATERMARK] == b2 and json.loads(state[w.DELETED_SINCE]) == [_B]


@pytest.mark.asyncio
@pytest.mark.parametrize("current", [True, False], ids=["current", "moves"])
async def test_a_kept_window_the_bare_clone_cannot_read_stays_owed_and_a_read_one_ends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, current: bool
) -> None:
    """Of the commits `DELETED_SINCE` holds, the pass retires the windows its bare clone
    can read and keeps the others, whether the watermark is at the target already or
    moves to it."""
    from server.code.app.index.scip_delta import ScipApplyStats

    older = "o" * 40
    _host(monkeypatch, tmp_path)
    state = {
        "git_head": _T,
        w.WATERMARK: _T if current else _B,
        w.DELETED_SINCE: json.dumps(sorted([_B, older])),
    }
    repo = _stateful_repo(state)
    repo.paths_written_after.return_value = []

    async def changed(co, base, head, *, deleted_only: bool = False) -> list[str]:
        if not deleted_only:
            return ["a/x.go"]
        if base == older:
            raise w.BaseUnknown("shallow")
        return ["a/gone.go"]

    applied = AsyncMock(return_value=ScipApplyStats())
    monkeypatch.setattr(w, "_unnamed_module_failure", AsyncMock(return_value=False))
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "restamp_current", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", _harness("done a\n", holds=("a/x.go",)))
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["a"]))
    monkeypatch.setattr(w, "_changed_paths", changed)
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", applied)
    await w._run_repo(repo, _Cfg(git_branch=""), w.CodeScipGoDeltaResult())
    gone = [c.args[3].deleted_files for c in applied.await_args_list if c.args[3].deleted_files]
    assert gone == [["a/gone.go"]]
    assert state[w.WATERMARK] == _T and json.loads(state[w.DELETED_SINCE]) == [older]


@pytest.mark.asyncio
async def test_a_current_tier_whose_kept_windows_all_stay_owed_writes_no_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No window read, nothing retired: the key stays as it is, unwritten."""
    _host(monkeypatch, tmp_path)
    state = {"git_head": _T, w.WATERMARK: _T, w.DELETED_SINCE: json.dumps([_B])}
    repo = _stateful_repo(state)
    repo.paths_written_after.return_value = []
    monkeypatch.setattr(w, "_unnamed_module_failure", AsyncMock(return_value=False))
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "restamp_current", AsyncMock())
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(side_effect=w.BaseUnknown("shallow")))
    await w._run_repo(repo, _Cfg(git_branch=""), w.CodeScipGoDeltaResult())
    assert json.loads(state[w.DELETED_SINCE]) == [_B] and w.DELETED_SINCE not in repo.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("owed", ["upload", "full retry"])
async def test_a_pass_keeps_an_owed_window_a_replica_behind_the_key_s_write_hides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, owed: str
) -> None:
    """`DELETED_SINCE` owes the window from `older`, which this host's bare clone cannot
    read, and the pass owes the one from its watermark too, an upload's or a full retry's,
    which its full run lists no deletion of (`_owe_first`). Every write of the key is
    built from the pass's read of it, so the pass reads it as the newest any replica
    holds: a read that missed `older` would drop it, and no pass would retire its
    window."""
    from server.code.app.index.scip_delta import ScipApplyStats

    older = "o" * 40
    _host(monkeypatch, tmp_path)
    state = {"git_head": _T, w.WATERMARK: _B, w.DELETED_SINCE: json.dumps([older])}
    if owed == "full retry":
        state[w.RETRY] = json.dumps({"a": ""})
    repo = _stateful_repo(state, details={w.WATERMARK: "batch-1" if owed == "upload" else ""})
    repo.paths_written_after.return_value = []
    _behind(repo, w.DELETED_SINCE)
    written: list[str] = []
    set_state = repo.set_state.side_effect

    async def recorded(org, ns, key, value, *a, **kw):
        if key == w.DELETED_SINCE:
            written.append(value)
        await set_state(org, ns, key, value, *a, **kw)

    repo.set_state.side_effect = recorded

    async def changed(co, base, head, *, deleted_only: bool = False) -> list[str]:
        if not deleted_only:
            return ["a/x.go"]
        if base == older:
            raise w.BaseUnknown("shallow")
        return ["a/gone.go"]

    applied = AsyncMock(return_value=ScipApplyStats())
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", _harness("done a\n", holds=("a/x.go",)))
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["a"]))
    monkeypatch.setattr(w, "_changed_paths", changed)
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", applied)
    await w._run_repo(repo, _Cfg(git_branch=""), w.CodeScipGoDeltaResult())
    gone = [c.args[3].deleted_files for c in applied.await_args_list if c.args[3].deleted_files]
    assert gone == [["a/gone.go"]]  # the watermark's window, retired
    assert (state[w.WATERMARK], state[w.DELETED_SINCE]) == (_T, json.dumps([older]))
    assert written and all(older in value for value in written), written


@pytest.mark.asyncio
@pytest.mark.parametrize("record", ["none", "module"])
async def test_a_pass_keeps_a_retry_a_replica_behind_the_key_s_write_hides_from_its_first_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, record: str
) -> None:
    """The previous pass failed `svc` from `a`, wrote the retry key and moved the
    watermark, and its record fails with kind `module` (or holds none). This pass reads
    the key on a replica behind that write, as the newest any replica holds: it runs
    `svc` from `a` beside the window's `lib`, which fails and is owed from the window's
    base. A read that missed the key would skip the retry, and beside the record, which
    the pass reads the same way, would read as a module failure no key names, clear the
    watermark and run every module in full."""
    from server.code.app.index.scip_delta import ScipApplyStats
    from server.code.domain.index import tier_health

    a = "a" * 40
    _host(monkeypatch, tmp_path)
    state = {"git_head": _T, w.WATERMARK: _B, w.RETRY: json.dumps({"svc": a})}
    if record == "module":
        t0 = datetime(2026, 1, 1, tzinfo=UTC)
        failed = tier_health.failed(None, "go", "TierDegraded: svc: scip-go failed: x", t0)
        state["tier_health:go"] = failed.to_json()
    repo = _stateful_repo(state)
    repo.paths_written_after.return_value = []
    _behind(repo, w.RETRY)
    logs = {"svc": "done svc\n", "lib": "skip lib: scip-go failed: x\n"}
    calls: list[tuple[str, list[str]]] = []

    async def fake_harness(co, base, head, out_dir, modules, cfg):
        calls.append((base, modules))
        return _built(out_dir, head, modules, "".join(logs[m] for m in modules or logs))

    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", fake_harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/x.go"]))
    monkeypatch.setattr(
        "server.code.app.index.scip_delta.apply_delta", AsyncMock(return_value=ScipApplyStats())
    )
    with pytest.raises(w.TierDegraded, match="lib: scip-go failed"):
        await w._run_repo(repo, _Cfg(git_branch=""), w.CodeScipGoDeltaResult())
    assert calls == [(a, ["svc"]), (_B, ["lib"])]
    assert state[w.WATERMARK] == _T and w.DELETED_SINCE not in state
    assert json.loads(state[w.RETRY]) == {"lib": _B}


@pytest.mark.asyncio
async def test_the_tracked_files_of_a_module_are_read_under_its_directory_as_written(
    tmp_path: Path,
) -> None:
    """`svc[old]` names that directory, not a pattern that also matches `svco`; '.' is
    every file. A directory git cannot list raises rather than reading as empty."""

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q")
    for name in ("svc[old]/a.go", "svco/b.go", "x.go"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("package a\n")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "one")
    assert await w._tracked_files(tmp_path, {"svc[old]"}) == ["svc[old]/a.go"]
    assert sorted(await w._tracked_files(tmp_path, {"."})) == ["svc[old]/a.go", "svco/b.go", "x.go"]
    with pytest.raises(RuntimeError):
        await w._tracked_files(tmp_path / "missing", {"."})


@pytest.mark.asyncio
async def test_the_deletions_of_a_window_are_the_paths_it_deletes_or_renames_away(
    tmp_path: Path,
) -> None:
    def git(*args: str) -> str:
        out = subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)
        return out.stdout.decode().strip()

    git("init", "-q")
    for name in ("a/gone.go", "a/moved.go", "a/kept.go"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(f"package a // {name}\n")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "one")
    base = git("rev-parse", "HEAD")
    (tmp_path / "a/gone.go").unlink()
    (tmp_path / "a/moved.go").rename(tmp_path / "a/new.go")
    (tmp_path / "a/kept.go").write_text("package a // edited\n")
    git("add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "two")
    head = git("rev-parse", "HEAD")
    deleted = await w._changed_paths(tmp_path, base, head, deleted_only=True)
    assert sorted(deleted) == ["a/gone.go", "a/moved.go"]


@pytest.mark.asyncio
@pytest.mark.revision_marks
@pytest.mark.parametrize("held", [False, True], ids=["settled", "fence-held"])
async def test_a_pass_settles_the_file_rows_fence_and_ties_the_rows_before_the_watermark_moves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, held: bool
) -> None:
    """A fast tier whose mirror is ahead of this one can write a Go row from a commit past
    the target before the pass's stamp: the pass takes and gives up the fence before it
    reads its target, so every file row stamped before then has landed when the rows the
    move reads current are tied to the target (`mark_uncovered`), and the watermark moves
    after. A held fence holds the pass (`FileRowsHeld`; `run_tier` skips the entry) before
    it reads or builds anything."""
    from contextlib import asynccontextmanager

    from server.code.store.index import base as store_base
    from server.core.lease_writes import FenceUnavailableError

    _host(monkeypatch, tmp_path)
    state = {"git_head": _T, w.WATERMARK: _B}
    repo = _stateful_repo(state)
    calls: list[str] = []

    @asynccontextmanager
    async def fence(namespaces: list[tuple[str, str]], **kw: Any):
        if held:
            raise FenceUnavailableError("a previous leased write is still settling", kind="busy")
        calls.append("fence")
        yield lambda _: None

    async def written_after(org, ns, key, tier, **kw: Any) -> list[str]:
        assert (key, kw["other_than"]) == (w.WATERMARK, _T) and w.WATERMARK not in repo.writes
        calls.append("read")
        return []

    monkeypatch.setattr(store_base, "file_rows_fence", fence)
    repo.paths_written_after.side_effect = written_after
    repo.scip_revision_marks.return_value = {}
    monkeypatch.setattr(w, "_unnamed_module_failure", AsyncMock(return_value=False))
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["a"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[]))
    result = w.CodeScipGoDeltaResult()
    if held:
        with pytest.raises(store_base.FileRowsHeld, match="the file-rows fence of 'org/code-go'"):
            await w._run_repo(repo, _Cfg(git_branch=""), result)
        assert state[w.WATERMARK] == _B and repo.writes == [] and calls == []
    else:
        await w._run_repo(repo, _Cfg(git_branch=""), result)
        assert calls == ["fence", "read"]
        assert state[w.WATERMARK] == _T and repo.writes == [w.WATERMARK]


@pytest.mark.asyncio
async def test_a_deletion_window_is_read_in_the_bare_clone(
    tmp_path: Path,
) -> None:
    """A deletion window is read in the entry's bare clone (`git_dir`), which holds every
    commit it fetched, not in the checkout, which holds the target's history only; a
    window from a base the clone lacks stays owed."""

    def git(*args: str) -> str:
        out = subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *args],
            check=True,
            capture_output=True,
            text=True,
        )
        return out.stdout.strip()

    git("init", "-q", "-b", "main")
    (tmp_path / "a").mkdir()
    for name in ("x.go", "gone.go"):
        (tmp_path / "a" / name).write_text("package a\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    git("rm", "-q", "a/gone.go")
    git("commit", "-qm", "target")
    target = git("rev-parse", "HEAD")
    applied = AsyncMock()
    cfg = _Cfg(git_dir=str(tmp_path / ".git"))
    with patch("server.code.app.index.scip_delta.apply_delta", applied):
        assert await w._retire_deleted(AsyncMock(), cfg, base, target) is True
        assert await w._retire_deleted(AsyncMock(), cfg, "e" * 40, target) is False
    assert [c.args[3].deleted_files for c in applied.await_args_list] == [["a/gone.go"]]


@pytest.mark.asyncio
async def test_a_window_base_the_checkout_lacks_stays_owed_for_the_full_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The bare clone reads the window, but the harness finds its base missing from the
    checkout (`BaseUnknown`, for a full run): the base is kept in `DELETED_SINCE` first,
    since the full run lists no deletion."""
    _host(monkeypatch, tmp_path)
    state = {"git_head": _T, w.WATERMARK: _B}
    repo = _stateful_repo(state)
    repo.paths_written_after.return_value = []
    monkeypatch.setattr(w, "_unnamed_module_failure", AsyncMock(return_value=False))
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["a"]))
    cfg = _Cfg(git_branch="")

    async def window(repo_dir: Path, base: str, head: str, **kw: Any) -> list[str]:
        assert repo_dir == Path(cfg.git_dir)  # the bare clone, not the checkout
        return ["a/x.go"]

    monkeypatch.setattr(w, "_changed_paths", window)
    monkeypatch.setattr(w, "_run_harness", AsyncMock(side_effect=w.BaseUnknown("not in checkout")))
    with pytest.raises(w.BaseUnknown):
        await w._run_repo(repo, cfg, w.CodeScipGoDeltaResult())
    assert json.loads(state[w.DELETED_SINCE]) == [_B] and state[w.WATERMARK] == _B


def _stop_a_pass(monkeypatch: pytest.MonkeyPatch, repo: AsyncMock, stop: str) -> None:
    """Make the pass stop at `stop`: at the retire of its owed deletions, at its move, at
    the end of the unbuilt marks once the move landed, or at the retry's clear after that;
    any other stop is the test's own."""
    stops = {"retire": "_retire_owed", "move": "_move_watermark", "end": "_end_unbuilt"}
    if stop in stops:
        monkeypatch.setattr(w, stops[stop], AsyncMock(side_effect=TimeoutError(stop)))
    put = repo.set_state.side_effect

    async def kept(org: str, ns: str, key: str, value: str, *args: Any, **kw: Any) -> Any:
        if stop == "clear" and key == w.RETRY and not value:
            raise TimeoutError(stop)
        return await put(org, ns, key, value, *args, **kw)

    repo.set_state.side_effect = kept


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["apply", "retire", "move", "end", "clear"])
async def test_a_retried_module_whose_delta_applied_runs_whole_after_any_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stop: str
) -> None:
    """`svc` is owed from `a`, and `c` changes its `go.mod`: its run from `a` applies the
    module's delta, before which the key names `svc` from a full run's base. The pass
    stops in that apply, at the retire of its owed deletions, at its move, at the end of
    the marks once the move landed, or at the retry's clear. `d` puts `a`'s `go.mod` back,
    so a run from `a` finds nothing to build, while the rows hold `c`'s build: the next pass
    runs `svc` in full and clears the key."""
    from server.code.app.index.scip_delta import ScipApplyStats

    a, b, c, d = (n * 40 for n in "abcd")
    mod = "svc/go.mod"
    windows = {(a, c): [mod], (b, c): [mod], (a, d): [], (b, d): [mod], (c, d): [mod]}
    state = {"git_head": c, w.WATERMARK: b, w.RETRY: json.dumps({"svc": a})}
    calls: list[tuple[str, str, list[str]]] = []

    async def harness(co, base, head, out, modules, cfg):
        calls.append((base, head, list(modules)))
        if base != "--full" and not windows[base, head]:
            return _built(out, head, modules, "skip svc (no Go change in window)\n")
        return _built(out, head, modules, "done svc\n")

    async def changed(co, base, head, *, deleted_only=False):
        return [] if deleted_only else windows[base, head]

    async def apply(repo, org, ns, delta, **kw):
        if stop == "apply" and delta.commit == c:
            raise TimeoutError(stop)
        return ScipApplyStats()

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["svc"]))
    monkeypatch.setattr(w, "_workspace_dirs", AsyncMock(return_value=[]))
    monkeypatch.setattr(w, "_tracked_files", AsyncMock(return_value=[]))
    monkeypatch.setattr(w, "_changed_paths", changed)
    monkeypatch.setattr("server.code.app.index.scip_delta.apply_delta", apply)
    repo = _stateful_repo(state)
    put = repo.set_state.side_effect
    with monkeypatch.context() as stopped:
        _stop_a_pass(stopped, repo, stop)
        p1, p2 = _patched(repo, [_Cfg()])
        with p1, p2:
            assert (await w.run_pass()).errors
    repo.set_state.side_effect = put
    state["git_head"] = d
    with p1, p2:
        assert not (await w.run_pass()).errors
    assert ("--full", d, ["svc"]) in calls and (a, d, ["svc"]) not in calls
    assert state[w.RETRY] == "" and state[w.WATERMARK] == d


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "log", ["done svc\n", "skip svc (no Go files)\n"], ids=["applies", "nothing-to-build"]
)
async def test_a_full_run_owes_a_retried_module_in_full_before_it_writes_its_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, log: str
) -> None:
    """With the watermark gone the pass runs in full, `svc` among its modules, which the
    key names from `a`. The run writes `svc`'s rows, by its delta or, when it finds nothing
    to build, by the retire and the marks of its files (`_apply_run`), and the key names it
    from a full run's base before that. The pass stops once its move landed: the next one
    runs `svc` in full, where a run from `a` would answer for none of those rows."""
    from server.code.app.index.scip_delta import ScipApplyStats

    a, c, d = "a" * 40, "c" * 40, "d" * 40
    state = {"git_head": c, w.WATERMARK: "", w.RETRY: json.dumps({"svc": a})}
    calls: list[tuple[str, str, list[str]]] = []

    async def harness(co, base, head, out, modules, cfg):
        calls.append((base, head, list(modules)))
        return _built(out, head, modules, log if head == c else "done svc\n")

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "server.code.app.index.scip_delta.apply_delta", AsyncMock(return_value=ScipApplyStats())
    )
    repo = _stateful_repo(state)
    p1, p2 = _patched(repo, [_Cfg()])
    with monkeypatch.context() as stopped:
        _stop_a_pass(stopped, repo, "end")
        with p1, p2:
            assert (await w.run_pass()).errors
    assert calls == [("--full", c, [])]
    assert json.loads(state[w.RETRY]) == {"svc": ""} and state[w.WATERMARK] == c
    state["git_head"] = d
    with p1, p2:
        assert not (await w.run_pass()).errors
    assert calls[1:] == [("--full", d, ["svc"])] and state[w.RETRY] == ""


def _versioned_repo(state: dict[str, str]) -> AsyncMock:
    """`_stateful_repo` whose rows carry the version each write gives them, one past the
    row the writer read (`past`) or past the key's last, as `set_state` does."""
    repo = _stateful_repo(state)
    versions: dict[str, int] = {}
    entry, put = repo.get_state_entry.side_effect, repo.set_state.side_effect

    async def get_state_entry(org, ns, key):
        if (found := await entry(org, ns, key)) is not None:
            found["version"] = versions.get(key, 0)
        return found

    async def set_state(org, ns, key, value, detail="", updated_at=None, past=None):
        versions[key] = past + 1 if past is not None else versions.get(key, 0) + 1
        await put(org, ns, key, value, detail, updated_at, past)
        return versions[key]

    repo.get_state_entry.side_effect = get_state_entry
    repo.set_state.side_effect = set_state
    return repo


def _retry_writes(repo: AsyncMock) -> list[str]:
    """The values written to the retry key through `repo` from now on, in order."""
    put = repo.set_state.side_effect
    written: list[str] = []

    async def set_state(org, ns, key, value, *args, **kw):
        if key == w.RETRY:
            written.append(value)
        return await put(org, ns, key, value, *args, **kw)

    repo.set_state.side_effect = set_state
    return written


@pytest.mark.asyncio
async def test_a_pass_another_pass_superseded_while_it_built_writes_no_retry_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two passes of one entry build at once, as where no lease keeps them apart: `svc` is
    owed from `a`, the watermark is at `b`, and both target `c`, which changes `lib`. While
    the second builds `svc`, the first runs: `svc` builds, `lib` fails, and it leaves `lib`
    owed from `b` with the watermark at `c`. The second's claim, before its first apply,
    finds the watermark moved, so it writes nothing, its key included, and the next pass
    runs `lib` again from `b`."""
    from server.code.app.index.entry_lock import tier_rows
    from server.code.app.index.scip_delta import ScipApplyStats

    a, b, c = "a" * 40, "b" * 40, "c" * 40
    state = {"git_head": c, w.WATERMARK: b, w.RETRY: json.dumps({"svc": a})}
    repo, cfg = _versioned_repo(state), _Cfg()
    calls: list[tuple[str, str, list[str]]] = []

    async def native() -> bool | str:
        async with tier_rows(w.WATERMARK, cfg.org, cfg.namespace):  # as `run_tier` runs it
            try:
                return await w._run_repo(repo, cfg, w.CodeScipGoDeltaResult())
            except Exception as e:  # noqa: BLE001 — the pass's outcome is what is checked
                return type(e).__name__

    overlaps = [True]  # once: the first pass runs while the second builds `svc`

    async def harness(co, base, head, out, modules, cfg_):
        calls.append((base, head, list(modules)))
        if overlaps and overlaps.pop():
            assert await native() == "TierDegraded"
            assert json.loads(state[w.RETRY]) == {"lib": b} and state[w.WATERMARK] == c
        log = "done svc\n" if "svc" in modules else "skip lib: scip-go failed: x\n"
        return _built(out, head, modules, log)

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/a.go"]))
    monkeypatch.setattr(
        "server.code.app.index.scip_delta.apply_delta", AsyncMock(return_value=ScipApplyStats())
    )
    assert await native() == "BuildSuperseded"
    assert json.loads(state[w.RETRY]) == {"lib": b}
    del calls[:]
    assert await native() == "TierDegraded"  # `lib` still fails, from `b`
    assert calls == [(b, c, ["lib"])] and json.loads(state[w.RETRY]) == {"lib": b}


@pytest.mark.asyncio
@pytest.mark.parametrize("retried", [False, True])
async def test_a_module_whose_delta_applied_is_built_whatever_line_names_it_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, retried: bool
) -> None:
    """The harness's output names `svc` failed though its delta applied, as a line a path
    the converter prints can spell (`skip svc: scip-go failed: ...` after a line break in
    a document's path). The harness writes no delta of a module whose step failed, so
    `svc` is built: it is owed nothing and fails nothing."""
    from server.code.domain.index import tier_health

    a, b, c = "a" * 40, "b" * 40, "c" * 40
    state = {"git_head": c, w.WATERMARK: b}
    if retried:
        state[w.RETRY] = json.dumps({"svc": a})
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    log = "done svc\nskip svc: scip-go failed: x\n"
    monkeypatch.setattr(w, "_run_harness", _harness(log, holds=("svc/a.go",)))
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["svc/a.go"]))
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        res = await w.run_pass()
    assert not res.modules_skipped and not res.errors
    assert tier_health.parse("go", state["tier_health:go"]).state == "ok"
    assert not state.get(w.RETRY) and state[w.WATERMARK] == c


@pytest.mark.asyncio
@pytest.mark.parametrize("runs", [True, False], ids=["runs", "no-runs"])
async def test_every_retry_key_write_holds_the_tier_s_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runs: bool
) -> None:
    """The stored key names `../x`, no module of the checkout, beside `svc` or alone. The
    pass drops it once its move landed, and every write of the key it makes holds the
    tier's rows (`claim_tier_rows`), as a pass that another one superseded while it built
    writes no key: the switch before `svc`'s apply, which keeps `../x`, and the clear
    after the move, or, with no run, that clear alone."""
    from server.code.app.index import entry_lock

    a, b, c = "a" * 40, "b" * 40, "c" * 40
    owed = {"../x": a, "svc": a} if runs else {"../x": a}
    state = {"git_head": c, w.WATERMARK: b, w.RETRY: json.dumps(owed)}
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", _harness("done svc\n"))
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[]))
    repo = _stateful_repo(state)
    put = repo.set_state.side_effect
    writes: list[tuple[str, bool]] = []

    async def set_state(org, ns, key, value, *args, **kw):
        if key == w.RETRY:
            claim = entry_lock._claim.get()
            writes.append((value, claim is not None and claim.lease is not None))
        return await put(org, ns, key, value, *args, **kw)

    repo.set_state.side_effect = set_state
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        assert not (await w.run_pass()).errors
    assert writes and all(held for _, held in writes), writes
    switched = [{"../x": a, "svc": ""}] if runs else []
    assert [json.loads(v or "{}") for v, _ in writes] == [*switched, {}]
    assert state[w.RETRY] == "" and state[w.WATERMARK] == c


@pytest.mark.asyncio
async def test_a_run_owes_its_retried_modules_in_full_in_one_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Three modules owed from `a` run together and each applies its delta: one write of
    the key, before the run's first apply, owes all three in full, and the clear after the
    move drops them. A write per apply would rewrite the whole map once per module."""
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    mods = ["api", "lib", "svc"]
    state = {"git_head": c, w.WATERMARK: b, w.RETRY: json.dumps(dict.fromkeys(mods, a))}
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", _harness("".join(f"done {m}\n" for m in mods)))
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=mods))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[]))
    repo = _stateful_repo(state)
    put = repo.set_state.side_effect
    writes: list[str] = []

    async def set_state(org, ns, key, value, *args, **kw):
        if key == w.RETRY:
            writes.append(value)
        return await put(org, ns, key, value, *args, **kw)

    repo.set_state.side_effect = set_state
    p1, p2 = _patched(repo, [_Cfg()])
    with p1, p2:
        assert not (await w.run_pass()).errors
    assert [json.loads(v or "{}") for v in writes] == [dict.fromkeys(mods, ""), {}]


@pytest.mark.asyncio
async def test_a_refused_delta_puts_back_the_bases_of_the_modules_its_run_has_not_applied(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`api` and `svc` are owed from `a` and run together; the run owes both in full before
    its first apply. `api`'s delta applies, then `svc`'s is refused (over the node cap): the
    pass stops with `svc` owed from `a` again, its rows untouched, so the next pass holds
    `svc`'s run from `a` (`refusal_held`) and runs `api`, whose rows hold `c`'s build, in
    full."""
    from server.code.app.index.scip_delta import ScipApplyStats

    a, b, c = "a" * 40, "b" * 40, "c" * 40
    state = {"git_head": c, w.WATERMARK: b, w.RETRY: json.dumps({"api": a, "svc": a})}
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 10)
    calls: list[tuple[str, str, list[str]]] = []

    async def harness(co, base, head, out, modules, cfg):
        calls.append((base, head, list(modules)))
        for m in modules:
            n = 5 if m == "svc" else 0
            files = [{"path": f"{m}/z{i}.go", "symbols": [], "edges": []} for i in range(n)]
            delta = {"delta_version": 1, "commit": head, "files": files}
            (out / f"{m}.json").write_text(json.dumps(delta))
        return Unmasked("".join(f"done {m}\n" for m in modules).encode())

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["api", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "server.code.app.index.scip_delta.apply_delta", AsyncMock(return_value=ScipApplyStats())
    )
    p1, p2 = _patched(_stateful_repo(state), [_Cfg()])
    with p1, p2:
        assert (await w.run_pass()).errors
    assert json.loads(state[w.RETRY]) == {"api": "", "svc": a}
    with p1, p2:
        await w.run_pass()
    assert calls[1:] == [("--full", c, ["api"])]
    assert json.loads(state[w.RETRY]) == {"svc": a}


@pytest.mark.asyncio
async def test_a_refused_delta_puts_back_the_base_another_pass_wrote_for_a_module_it_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The watermark is at `b`, and another pass writes `svc` owed from `a` once this one
    has read the key, empty. The window from `b` changes `svc`, which builds, and the run
    owes it in full before its apply; the delta is refused (over the node cap): the pass
    stops with `svc` owed from `a` again, as the key owed it before, its rows untouched."""
    from server.code.app.index.scip_delta import ScipApplyStats

    a, b, c = "a" * 40, "b" * 40, "c" * 40
    state = {"git_head": c, w.WATERMARK: b}
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 10)
    real_owe_first = w._owe_first

    async def owe_first(*args, **kw):  # once the pass read the key
        state[w.RETRY] = json.dumps({"svc": a})
        return await real_owe_first(*args, **kw)

    async def harness(co, base, head, out, modules, cfg_):
        assert (base, modules) == (b, ["svc"])
        files = [{"path": f"svc/z{i}.go", "symbols": [], "edges": []} for i in range(5)]
        (out / "svc.json").write_text(json.dumps({"delta_version": 1, "commit": c, "files": files}))
        return Unmasked(b"done svc\n")

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["svc"]))
    monkeypatch.setattr(w, "_workspace_dirs", AsyncMock(return_value=[]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["svc/x.go"]))
    monkeypatch.setattr(w, "_owe_first", owe_first)
    monkeypatch.setattr(
        "server.code.app.index.scip_delta.apply_delta", AsyncMock(return_value=ScipApplyStats())
    )
    repo = _versioned_repo(state)
    written = _retry_writes(repo)
    assert await _native_pass(repo, _Cfg()) == "FileRefused"
    assert [json.loads(v) for v in written] == [{"svc": ""}, {"svc": a}]
    assert json.loads(state[w.RETRY]) == {"svc": a} and state[w.WATERMARK] == b


@pytest.mark.asyncio
async def test_a_refused_delta_puts_back_the_key_with_the_entry_of_a_module_the_checkout_lacks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The watermark is at `b`, the key owes `svc` from `a` and the root from `b`, and the
    target holds no `svc/go.mod`: the pass runs the root from `b` alone. The run owes the
    root in full before its apply, and its delta is refused (over the node cap): the key
    the refusal puts back owes the root from `b` again and still holds `svc` from `a`, as
    every write of the key before the pass's move does (`_absorb`)."""
    from server.code.app.index.scip_delta import ScipApplyStats

    a, b, c = "a" * 40, "b" * 40, "c" * 40
    state = {"git_head": c, w.WATERMARK: b, w.RETRY: json.dumps({"svc": a, ".": b})}
    monkeypatch.setattr(w.settings, "code_scip_delta_max_nodes", 10)
    calls: list[tuple[str, list[str]]] = []

    async def harness(co, base, head, out, modules, cfg_):
        calls.append((base, list(modules)))
        files = [{"path": f"z{i}.go", "symbols": [], "edges": []} for i in range(5)]
        (out / ".json").write_text(json.dumps({"delta_version": 1, "commit": head, "files": files}))
        return Unmasked(b"done .\n")

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=[""]))
    monkeypatch.setattr(w, "_workspace_dirs", AsyncMock(return_value=[]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "server.code.app.index.scip_delta.apply_delta", AsyncMock(return_value=ScipApplyStats())
    )
    repo = _versioned_repo(state)
    written = _retry_writes(repo)
    assert await _native_pass(repo, _Cfg()) == "FileRefused"
    assert calls == [(b, ["."])]
    assert [json.loads(v) for v in written] == [{".": "", "svc": a}, {".": b, "svc": a}]
    assert json.loads(state[w.RETRY]) == {".": b, "svc": a} and state[w.WATERMARK] == b


@pytest.mark.asyncio
async def test_a_run_writes_the_retry_key_before_its_apply_only_where_it_owes_a_module_anew(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The key names `../x`, no module of the checkout, and the window from `b` changes
    `lib` and `svc`: `svc` builds and `lib` fails. The run owes none of its modules anew
    before its apply, so the pass writes the key once before its move, `lib` owed from `b`
    beside the name, and once after it, the name dropped."""
    from server.code.app.index.scip_delta import ScipApplyStats

    a, b, c = "a" * 40, "b" * 40, "c" * 40
    state = {"git_head": c, w.WATERMARK: b, w.RETRY: json.dumps({"../x": a})}
    repo = _versioned_repo(state)
    written = _retry_writes(repo)

    async def harness(co, base, head, out, modules, cfg_):
        return _built(out, head, modules, "skip lib: scip-go failed: x\ndone svc\n")

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_workspace_dirs", AsyncMock(return_value=[]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["lib/y.go", "svc/x.go"]))
    monkeypatch.setattr(
        "server.code.app.index.scip_delta.apply_delta", AsyncMock(return_value=ScipApplyStats())
    )
    assert await _native_pass(repo, _Cfg()) == "TierDegraded"  # `lib` failed
    assert repo.writes == [w.RETRY, w.WATERMARK, w.RETRY]
    assert [json.loads(v) for v in written] == [{"../x": a, "lib": b}, {"lib": b}]
    assert json.loads(state[w.RETRY]) == {"lib": b}


def _named_task(name: str) -> bool:
    """Whether the task running now is the one named `name` (`asyncio.create_task`)."""
    import asyncio

    task = asyncio.current_task()
    return task is not None and task.get_name() == name


async def _native_pass(repo: AsyncMock, cfg: Any) -> object:
    """`_run_repo` as `run_tier` runs it (`tier_rows`), its outcome or its error's name."""
    from server.code.app.index.entry_lock import tier_rows

    async with tier_rows(w.WATERMARK, cfg.org, cfg.namespace):
        try:
            return await w._run_repo(repo, cfg, w.CodeScipGoDeltaResult())
        except Exception as e:  # noqa: BLE001 — the pass's outcome is what is checked
            return type(e).__name__


@pytest.mark.asyncio
async def test_a_pass_that_read_the_key_before_another_cleared_it_writes_none_before_its_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`svc` and `gone` are owed from `a`, the watermark at `b`. `p` runs to `c`, and `q`
    reads the key while `p` builds; `q`'s target `d` removes `gone`, and `q` stops after its
    listing of the modules, before its claim, as one that `p`'s move supersedes. `p` builds
    `svc` and clears the key; `q`'s drop of `gone` is no write of it. `d` puts back `a`'s
    `go.mod` of `svc`: the next pass runs `svc` from `c`, not from `a`, where it would find
    nothing to build."""
    import asyncio

    from server.code.app.index.scip_delta import ScipApplyStats

    a, b, c, d = (n * 40 for n in "abcd")
    state = {"git_head": c, w.WATERMARK: b, w.RETRY: json.dumps({"svc": a, "gone": a})}
    repo, cfg = _versioned_repo(state), _Cfg()
    calls: list[tuple[str, str, list[str]]] = []
    fetched = asyncio.Event()
    q: list[asyncio.Task[object]] = []

    async def module_dirs(co):
        return ["svc"] if _named_task("q") or state["git_head"] == d else ["gone", "svc"]

    async def fetch(checkout, *args, **kw):
        if _named_task("q"):
            await fetched.wait()  # `q` read the key before `p`'s writes

    async def owe_first(*args, **kw):
        if _named_task("q"):
            raise TimeoutError("q stops before its claim")
        return await real_owe_first(*args, **kw)

    async def harness(co, base, head, out, modules, cfg_):
        calls.append((base, head, list(modules)))
        if not q:
            state["git_head"] = d
            q.append(asyncio.create_task(_native_pass(repo, cfg), name="q"))
            await asyncio.sleep(0.05)  # `q` reads the watermark and the key, then fetches
            state["git_head"] = c
        if (base, head) == (a, d):  # `d` puts back `a`'s go.mod: nothing to build from `a`
            return _built(out, head, modules, "skip svc (no Go change in window)\n")
        return _built(out, head, modules, "".join(f"done {m}\n" for m in modules))

    real_owe_first = w._owe_first
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", fetch)
    monkeypatch.setattr(w, "_run_harness", harness)
    monkeypatch.setattr(w, "_module_dirs", module_dirs)
    monkeypatch.setattr(w, "_workspace_dirs", AsyncMock(return_value=[]))
    monkeypatch.setattr(w, "_tracked_files", AsyncMock(return_value=[]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=["svc/go.mod"]))
    monkeypatch.setattr(w, "_owe_first", owe_first)
    monkeypatch.setattr(
        "server.code.app.index.scip_delta.apply_delta", AsyncMock(return_value=ScipApplyStats())
    )
    assert await _native_pass(repo, cfg) is True
    fetched.set()
    assert await q[0] == "TimeoutError"
    assert state[w.RETRY] == "" and state[w.WATERMARK] == c
    state["git_head"] = d
    del calls[:]
    assert await _native_pass(repo, cfg) is True
    assert calls == [(c, d, ["svc"])]


@pytest.mark.asyncio
async def test_a_pass_keeps_the_full_run_base_a_stopped_pass_left_in_the_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`svc` and `lib` are owed from `a`, the branch at the watermark `b`. While `p` builds,
    `q` runs both at `b`, owes both in full, applies their deltas and stops before its
    move: an apply of the watermark's commit, which no claim marks (`name_pass_apply`).
    `p`'s claim finds the watermark unmoved; `svc` fails in `p` and `lib` builds from `a`.
    The rows of both hold `q`'s build, and the key does not say at which commit `q` applied
    them, so the key `p` leaves owes both in full: `svc` not from `a`, and `lib` past `p`'s
    move too (`_keep_owed_whole`)."""
    import asyncio

    from server.code.app.index.scip_delta import ScipApplyStats

    a, b = "a" * 40, "b" * 40
    state = {"git_head": b, w.WATERMARK: b, w.RETRY: json.dumps({"svc": a, "lib": a})}
    repo, cfg = _versioned_repo(state), _Cfg()
    q: list[asyncio.Task[object]] = []

    async def move(*args, **kw):
        if _named_task("q"):
            raise TimeoutError("q stops before its move")
        return await real_move(*args, **kw)

    async def harness(co, base, head, out, modules, cfg_):
        if not q:  # `q` runs and stops while `p` builds
            q.append(asyncio.create_task(_native_pass(repo, cfg), name="q"))
            assert await q[0] == "TimeoutError"
            assert json.loads(state[w.RETRY]) == {"svc": "", "lib": ""}
        if _named_task("q"):
            return _built(out, head, modules, "done lib\ndone svc\n")
        return _built(out, head, modules, "skip svc: go mod download failed: x\ndone lib\n")

    real_move = w._move_watermark
    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=[]))
    monkeypatch.setattr(w, "_move_watermark", move)
    monkeypatch.setattr(
        "server.code.app.index.scip_delta.apply_delta", AsyncMock(return_value=ScipApplyStats())
    )
    assert await _native_pass(repo, cfg) == "TierDegraded"  # `svc` failed in `p`
    assert json.loads(state[w.RETRY]) == {"svc": "", "lib": ""} and state[w.WATERMARK] == b


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mine", "stored", "failing", "owed", "taken"),
    [
        ({}, {"svc": "a"}, {}, {"svc": "a"}, {"svc": "a"}),  # failed in another pass at `a`
        ({}, {"svc": ""}, {}, {"svc": ""}, {"svc": ""}),  # another pass wrote its rows
        ({"svc": "b"}, {"svc": "a"}, {}, {"svc": ""}, {"svc": "a"}),  # two commits
        ({"svc": "b"}, {"svc": ""}, {}, {"svc": ""}, {"svc": ""}),
        ({"svc": ""}, {"svc": "a"}, {}, {"svc": ""}, {}),  # owed in full already
        ({"svc": "a"}, {"svc": "a"}, {}, {"svc": "a"}, {}),
        ({}, {"svc": "a"}, {"svc": "a"}, {"svc": "a"}, {"svc": "a"}),  # fails from `a` here too
        ({}, {"svc": "a"}, {"svc": "b"}, {"svc": ""}, {"svc": "a"}),  # and from `b`
        # no module here: kept until the move
        ({"lib": "b"}, {"lib": "b", "../x": "a"}, {}, {"lib": "b", "../x": "a"}, {}),
    ],
)
async def test_a_pass_keeps_what_another_wrote_to_the_retry_key_after_its_read(
    mine: dict[str, str],
    stored: dict[str, str],
    failing: dict[str, str],
    owed: dict[str, str],
    taken: dict[str, str],
) -> None:
    """The key a pass leaves before its move holds its own map (`mine`) and the modules
    still failing, with each module of the checkout that another pass wrote to the key
    (`stored`) since this one read it: from that pass's base where this one does not name
    the module, and in full where the two name it from different commits, which answers
    for the unbuilt marks from both. An entry of a module the checkout lacks stays as the
    key holds it. `taken` holds what the pass took, as the key held it."""
    state = {w.RETRY: json.dumps(stored)}
    found: dict[str, str] = {}
    repo, dirs = _stateful_repo(state), ["lib", "svc"]
    assert await w._owe_before_move(repo, _Cfg(), dirs, dict(mine), failing, found, ()) == owed
    assert json.loads(state[w.RETRY]) == owed
    assert found == taken


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wrote", "mine", "marked", "owed", "taken"),
    [
        ("a", {}, True, {".": "a"}, {".": "a"}),  # the root holds the file `svc` marked
        ("a", {".": "c"}, True, {".": ""}, {".": "a"}),  # owed from another commit: in full
        ("a", {".": "a"}, True, {".": "a"}, {}),  # owed so already, as `_known_retry` leaves it
        ("a", {}, False, {}, {}),  # no file of it marked: nothing owed
        ("", {}, True, {".": ""}, {".": ""}),  # `svc` owed in full, its mark from `a` stands
    ],
    ids=["unowed", "other-base", "owed", "unmarked", "in-full"],
)
async def test_a_pass_owes_the_module_that_holds_the_marks_of_one_another_wrote_it_lacks(
    wrote: str, mine: dict[str, str], marked: bool, owed: dict[str, str], taken: dict[str, str]
) -> None:
    """Another pass, whose checkout holds `svc/go.mod`, wrote `svc` to the key from `a` once
    this one read it, or in full, and marked `svc/old.go` from `a`. This pass's checkout
    holds no `svc` module, and the root holds the file: the root is owed from the entry's
    base in `svc`'s place, or in full where this pass's map owes it from another commit,
    as `_known_retry` owes it for a key the pass read, and is taken as owed from there,
    which keeps it past the move unless a run of the pass builds it from there or in full
    (`_still_owed`). The key the pass writes before its move keeps `svc` as it holds it,
    which the write after the move leaves out (`_owe_after_move`)."""
    state = {w.RETRY: json.dumps({"svc": wrote})}
    if marked:
        state["scip_stale:go:svc/old.go"] = "unbuilt:a"
    found: dict[str, str] = {}
    repo, dirs = _marked_repo(state), ["", "lib"]
    left = {**owed, "svc": wrote}
    assert await w._owe_before_move(repo, _Cfg(), dirs, dict(mine), {}, found, ()) == left
    assert json.loads(state[w.RETRY]) == left
    assert found == taken


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["svc", "none"])
async def test_a_pass_keeps_a_retry_another_wrote_whatever_write_of_the_key_it_makes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, window: str
) -> None:
    """The watermark is at `b`, and another pass, at the same watermark, writes a module to
    the key once this one has read it: `lib` from `b` beside the `svc` from `a` this pass
    retries, or `svc` from `b` beside a name that is no module of the checkout. This pass
    either retries `svc` from `a`, which builds and writes the key before its apply
    (`_owe_whole`), or finds no Go change in its window. Either way its move leaves the
    other pass's module owed from `b`: no run of it built that module from there."""
    from server.code.app.index.scip_delta import ScipApplyStats

    a, b, c = "a" * 40, "b" * 40, "c" * 40
    mine, theirs = ({"svc": a}, {"lib": b}) if window == "svc" else ({"../x": a}, {"svc": b})
    state = {"git_head": c, w.WATERMARK: b, w.RETRY: json.dumps(mine)}
    repo, cfg = _versioned_repo(state), _Cfg()
    real_owe_first = w._owe_first

    async def owe_first(*args, **kw):  # once the pass read the key
        state[w.RETRY] = json.dumps({**mine, **theirs})
        return await real_owe_first(*args, **kw)

    async def harness(co, base, head, out, modules, cfg_):
        assert (base, modules) == (a, ["svc"])
        return _built(out, head, modules, "done svc\n")

    _host(monkeypatch, tmp_path)
    monkeypatch.setattr(w, "git", AsyncMock())
    monkeypatch.setattr(w, "_run_harness", harness)
    monkeypatch.setattr(w, "_module_dirs", AsyncMock(return_value=["lib", "svc"]))
    monkeypatch.setattr(w, "_workspace_dirs", AsyncMock(return_value=[]))
    changed = ["svc/x.go"] if window == "svc" else ["README.md"]
    monkeypatch.setattr(w, "_changed_paths", AsyncMock(return_value=changed))
    monkeypatch.setattr(w, "_owe_first", owe_first)
    monkeypatch.setattr(
        "server.code.app.index.scip_delta.apply_delta", AsyncMock(return_value=ScipApplyStats())
    )
    assert await _native_pass(repo, cfg) is True
    assert state[w.WATERMARK] == c
    assert json.loads(state[w.RETRY]) == theirs


def test_a_module_another_pass_wrote_to_the_key_stays_owed_until_a_run_of_its_base_builds_it() -> (
    None
):
    """A run from another base ends none of the module's unbuilt marks from the entry's, and
    only a full run answers for a module owed in full."""
    taken = {"api": "a", "lib": "", "svc": "a"}
    assert w._still_owed(taken, [("b", {"lib", "svc"}), ("a", {"api", "lib"})]) == {
        "lib": "",
        "svc": "a",
    }
    assert w._still_owed(taken, [("", {"api", "lib", "svc"})]) == {}
    assert w._still_owed(taken, []) == taken
