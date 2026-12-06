"""A repository added from the UI carries `exclude_generated`
and `scip_producer`; an empty producer is inferred from the tree's build
manifests, and each compiler-tier worker owns an entry only for its own."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from server.code.api.models_repos import CodeRepoAddInput
from server.code.app.index import producer_inference as pi
from server.code.app.index.repo_registry import row_to_config
from tests.unit.code_fixtures import repo_config


def test_manifests_name_their_producers() -> None:
    assert pi.infer_producers(["go.mod", "cmd/main.go"]) == ["go"]
    assert pi.infer_producers(["svc/go.mod", "svc/main.go"]) == ["go"]  # a monorepo: below the root
    assert pi.infer_producers(["package.json", "src/a.js", "jsconfig.json"]) == ["typescript"]
    assert pi.infer_producers(["CMakeLists.txt", "src/a.cpp"]) == ["clang"]
    # a vendored library's CMake file is not the repository's build
    assert pi.infer_producers(["contrib/zlib/CMakeLists.txt", "src/a.cpp"]) == []
    assert pi.infer_producers(["pyproject.toml", "pkg/a.py"]) == ["python"]
    # a platform monorepo names several tiers, in one stable order
    assert pi.infer_producers(["svc/go.mod", "ui/package.json", "pyproject.toml"]) == [
        "go",
        "typescript",
        "python",
    ]
    assert pi.infer_producers(["README.md", "docs/a.md"]) == []


def test_a_named_tier_runs_and_a_detected_one_runs_unless_excluded() -> None:
    named = _Entry(scip_producer="clang", scip_extra_producers=("typescript",))
    assert pi.selected_by(named, "clang", ["go"]) == "scip_producer"
    assert pi.selected_by(named, "typescript", []) == "scip_extra_producers"
    assert pi.selected_by(named, "go", ["go"]) == "tree"
    assert pi.selected_by(named, "python", ["go"]) == ""
    excluding = _Entry(scip_producer="clang", scip_excluded_producers=("python",))
    assert pi.selected_by(excluding, "python", ["python"]) == ""
    # naming a tier beats excluding it
    both = _Entry(scip_producer="python", scip_excluded_producers=("python",))
    assert pi.selected_by(both, "python", ["python"]) == "scip_producer"
    # an entry naming none defers to its tree
    assert pi.selected_by(_Entry(), "go", ["go", "typescript"]) == "tree"
    assert pi.selected_by(_Entry(), "clang", []) == ""


def test_the_status_names_the_rule_behind_each_tier() -> None:
    cfg = _Entry(
        scip_producer="python",
        scip_extra_producers=("typescript",),
        scip_excluded_producers=("clang",),
    )
    assert pi.tier_rules(cfg, ["go", "clang", "typescript", "python"]) == {
        "python": "scip_producer",
        "typescript": "scip_extra_producers",
        "go": "tree",
        "clang": "scip_excluded_producers",
    }
    assert pi.tier_rules(cfg, []) == {
        "python": "scip_producer",
        "typescript": "scip_extra_producers",
    }


@pytest.mark.asyncio
async def test_tree_producers_reads_root_markers_then_a_go_mod_below() -> None:
    repo = AsyncMock()
    repo.live_paths_present.return_value = {"package.json", "jsconfig.json"}
    repo.live_paths_named.return_value = ["services/go.mod"]
    assert await pi.tree_producers(repo, "o", "n") == ["go", "typescript"]
    repo.live_paths_present.assert_awaited_once()
    repo.live_paths_named.assert_awaited_once_with("o", "n", "go.mod", limit=1)
    # a root go.mod needs no second read
    repo2 = AsyncMock()
    repo2.live_paths_present.return_value = {"go.mod"}
    assert await pi.tree_producers(repo2, "o", "n") == ["go"]
    repo2.live_paths_named.assert_not_awaited()


def _Entry(**kw: Any) -> Any:
    return repo_config(**{"org": "o", "namespace": "n", "scip_producer": "", **kw})


@pytest.mark.asyncio
async def test_worker_ownership_by_name_or_by_marker() -> None:
    repo = AsyncMock()
    repo.live_paths_present.return_value = {"go.mod"}
    repo.live_paths_named.return_value = []
    assert await pi.worker_owns(repo, _Entry(), "go") is True
    assert await pi.worker_owns(repo, _Entry(), "typescript") is False
    assert await pi.worker_owns(repo, _Entry(), "clang") is False

    # a named tier owns its entry without a tree read
    quiet = AsyncMock()
    assert await pi.worker_owns(quiet, _Entry(scip_producer="clang"), "clang") is True
    quiet.live_paths_present.assert_not_awaited()
    # a tier the tree calls for runs beside the named one
    assert await pi.worker_owns(repo, _Entry(scip_producer="clang"), "go") is True
    assert await pi.worker_owns(repo, _Entry(scip_producer="clang"), "typescript") is False


def test_the_tiers_an_entry_runs_follow_its_tree() -> None:
    cfg = _Entry(scip_producer="clang", scip_excluded_producers=("python",))
    assert pi.runnable_producers(cfg, ["go", "python"]) == ("clang", "go")
    assert pi.runnable_producers(cfg, []) == ("clang",)
    # the tree unknown: every tier the entry may run
    assert pi.runnable_producers(cfg) == ("clang", "go", "typescript")


@pytest.mark.asyncio
async def test_an_unread_tree_is_none_not_an_empty_one() -> None:
    """A status or coverage answer then waits on every tier the entry may run."""
    repo = AsyncMock()
    repo.live_paths_present.side_effect = RuntimeError("manifest read timed out")
    assert await pi.read_tree(repo, _Entry(scip_producer="clang"), "b" * 40) is None


@pytest.mark.asyncio
async def test_a_tree_read_while_the_head_moves_is_not_kept_for_the_old_head() -> None:
    """The next head is published while the read runs, so what it saw is that head's tree.
    The old head gets no entry from it, and the caller judging on the old head is told the
    tree is unread."""
    cfg = _Entry(scip_producer="clang")
    b, c = "b" * 40, "c" * 40

    class HeadMoves:
        head, paths, moves = b, {"go.mod"}, True

        async def all_state(self, org: str, ns: str) -> dict[str, Any]:
            return {"git_head": {"value": self.head}}

        async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
            if self.moves:
                self.head, self.paths = c, set()  # c removes the go.mod
            return {p for p in paths if p in self.paths}

        async def live_paths_named(self, org: str, ns: str, name: str, *, limit: int) -> list[str]:
            return []

    repo = HeadMoves()
    assert await pi.read_tree(repo, cfg, b) is None
    repo.head, repo.moves = b, False
    repo.paths = {"go.mod"}
    assert await pi.read_tree(repo, cfg, b) == ["go"]


@pytest.mark.asyncio
async def test_a_tree_read_is_kept_but_a_failed_one_is_not() -> None:
    """A tree with no build file is an answer and is kept for its head; a failed read is
    retried, and so is a read at a new head."""
    cfg = _Entry(scip_producer="clang")
    b, c = "b" * 40, "c" * 40
    failing = AsyncMock()
    failing.live_paths_present.side_effect = RuntimeError("manifest read timed out")
    assert await pi.read_tree(failing, cfg, b) is None
    bare = AsyncMock()
    bare.live_paths_present.return_value = set()
    bare.live_paths_named.return_value = []
    bare.all_state.return_value = {"git_head": {"value": b}}
    assert await pi.read_tree(bare, cfg, b) == []
    assert await pi.read_tree(bare, cfg, b) == []
    assert bare.live_paths_present.await_count == 1
    bare.all_state.return_value = {"git_head": {"value": c}}
    assert await pi.read_tree(bare, cfg, c) == []
    assert bare.live_paths_present.await_count == 2


@pytest.mark.asyncio
async def test_an_excluded_tier_does_not_run_though_the_tree_calls_for_it() -> None:
    repo = AsyncMock()
    repo.live_paths_present.return_value = {"go.mod", "pyproject.toml"}
    repo.live_paths_named.return_value = []
    cfg = _Entry(scip_producer="clang", scip_excluded_producers=("python",))
    assert await pi.worker_owns(repo, cfg, "go") is True
    repo.live_paths_present.reset_mock()
    assert await pi.worker_owns(repo, cfg, "python") is False
    repo.live_paths_present.assert_not_awaited()  # the entry's answer needs no tree read
    # an entry naming no producer can exclude too
    assert await pi.worker_owns(repo, _Entry(scip_excluded_producers=("go",)), "go") is False
    # a tier the entry names runs even when it is also excluded
    both = _Entry(scip_extra_producers=("python",), scip_excluded_producers=("python",))
    assert await pi.worker_owns(repo, both, "python") is True


def test_registry_row_carries_the_knobs_and_defaults_them_for_old_rows() -> None:
    row = {
        "org": "o",
        "namespace": "code-x",
        "repo": "acme/x",
        "git_branch": "main",
        "path_prefixes": [],
        "exclude": ["*.snap"],
        "classification": "standard",
        "join_policy": "open",
        "github_token_enc": "",
        "exclude_generated": True,
        "scip_producer": "go",
    }
    cfg = row_to_config(row)
    assert cfg.exclude_generated is True and cfg.scip_producer == "go"
    old = {k: v for k, v in row.items() if k not in ("exclude_generated", "scip_producer")}
    cfg_old = row_to_config(old)
    assert cfg_old.exclude_generated is False and cfg_old.scip_producer == ""  # inferred


def test_add_input_defaults_and_choices() -> None:
    inp = CodeRepoAddInput(org="o", repo="acme/x")
    assert inp.exclude_generated is True and inp.scip_producer == ""
    assert CodeRepoAddInput(org="o", repo="acme/x", scip_producer="go").scip_producer == "go"
    with pytest.raises(ValidationError):
        CodeRepoAddInput(org="o", repo="acme/x", scip_producer="rust")


@pytest.mark.asyncio
async def test_insert_entry_writes_the_knobs(monkeypatch) -> None:
    from server.code.app.index import repo_registry as reg

    ch = AsyncMock()
    await reg.insert_entry(
        org="o",
        namespace="code-x",
        repo="acme/x",
        branch="main",
        classification="standard",
        join_policy="open",
        github_token="",
        path_prefixes=[],
        exclude=[],
        created_by="me",
        exclude_generated=False,
        scip_producer="typescript",
        ch=ch,
    )
    table, rows = ch.insert.await_args.args
    assert table == "loom.code_repos"
    assert rows[0]["exclude_generated"] is False and rows[0]["scip_producer"] == "typescript"


def test_registry_entry_gets_its_own_checkout(monkeypatch, tmp_path) -> None:
    """A Repositories-page entry never shares the operator entry's checkout: a tier
    pass would check that repository out over it (the operator's C++ and Python
    tiers then fail on every pass)."""
    from server.code.app.index.compiler_tier import resolve_checkout
    from server.code.app.index.repo_registry import settings as reg_settings
    from server.code.domain.index.repos import checkout_for

    monkeypatch.setattr(reg_settings, "code_repos_root", str(tmp_path))
    monkeypatch.setattr(reg_settings, "code_scip_checkout_dir", str(tmp_path / "checkout"))
    row = {"org": "o", "namespace": "code-x", "repo": "acme/x", "scip_producer": "python"}
    cfg = row_to_config(row)
    assert checkout_for(cfg, "python") == str(tmp_path / "checkout-code-x")
    (tmp_path / "acme__x.git").mkdir()
    checkout, _bare, missing = resolve_checkout(cfg, "python")
    assert missing is None and (checkout / ".git").is_dir()  # created on first use
    assert not (tmp_path / "checkout").exists()
