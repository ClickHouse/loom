"""A repository entry can run more than one compiler tier: `scip_extra_producers`
names the tiers beside its primary `scip_producer`, each in its own checkout, a tier its
tree calls for runs too unless `scip_excluded_producers` drops it, and `scip_ts_projects`
names the TypeScript projects of a tree whose root is not one."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from server.code.app.index.producer_inference import (
    TREE_KEY,
    infer_producers,
    tree_scope,
    worker_owns,
)
from server.code.domain.index.compiler_tiers import owns_path
from server.code.domain.index.repos import RepoConfig, checkout_for


def _cfg(**kw) -> RepoConfig:
    base = dict(
        org="o",
        namespace="code-x",
        repo="o/x",
        git_dir="var/code_repos/x.git",
        git_remote="",
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        scip_checkout_dir="var/code_repos/checkout-x",
        scip_producer="python",
    )
    base.update(kw)
    return RepoConfig(**base)


def _tree(*manifests: str) -> AsyncMock:
    """A repository whose head's published tree holds these build files."""
    head = "b" * 40
    row = f"{head}:{tree_scope(_cfg())}:{','.join(infer_producers(manifests))}"
    repo = AsyncMock()
    repo.get_states.return_value = {"git_head": head, TREE_KEY: row}
    return repo


def test_extra_producers_are_owned_beside_the_primary_one() -> None:
    cfg = _cfg(scip_extra_producers=("typescript",))
    bare = _tree()
    owned = {p: asyncio.run(worker_owns(bare, cfg, p)) for p in ("python", "typescript", "go")}
    assert owned == {"python": True, "typescript": True, "go": False}
    assert not asyncio.run(worker_owns(bare, _cfg(), "typescript"))


def test_a_tier_the_tree_calls_for_runs_beside_the_named_ones() -> None:
    cfg = _cfg(scip_extra_producers=("typescript",))
    tree = _tree("pyproject.toml", "go.mod", "CMakeLists.txt")
    owned = {
        p: asyncio.run(worker_owns(tree, cfg, p)) for p in ("python", "typescript", "go", "clang")
    }
    assert owned == {"python": True, "typescript": True, "go": True, "clang": True}


def test_an_excluded_tier_stays_off_though_the_tree_calls_for_it() -> None:
    cfg = _cfg(scip_producer="clang", scip_excluded_producers=("python",))
    tree = _tree("CMakeLists.txt", "pyproject.toml", "go.mod")
    owned = {p: asyncio.run(worker_owns(tree, cfg, p)) for p in ("clang", "python", "go")}
    assert owned == {"clang": True, "python": False, "go": True}


def test_each_extra_producer_indexes_its_own_checkout() -> None:
    cfg = _cfg(scip_extra_producers=("typescript",))
    assert checkout_for(cfg, "python") == "var/code_repos/checkout-x"
    assert checkout_for(cfg, "typescript") == "var/code_repos/checkout-x.typescript"
    assert checkout_for(_cfg(scip_producer="typescript"), "typescript") == (
        "var/code_repos/checkout-x"
    )


def test_an_entry_naming_no_producer_keeps_its_checkout_for_scip_clang() -> None:
    cfg = _cfg(scip_producer="")
    assert checkout_for(cfg, "clang") == "var/code_repos/checkout-x"
    assert checkout_for(cfg, "python") == "var/code_repos/checkout-x.python"
    assert checkout_for(cfg, "typescript") == "var/code_repos/checkout-x.typescript"


def test_the_entry_json_carries_the_extra_producers_and_the_projects(monkeypatch) -> None:
    from server.code.domain.index import repos
    from server.settings import settings

    entry = {
        "namespace": "code-x",
        "org": "o",
        "repo": "o/x",
        "scip_producer": "python",
        "scip_extra_producers": ["typescript"],
        "scip_excluded_producers": ["clang", "go"],
        "scip_ts_projects": "frontend, sdk/typescript",
    }
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    (cfg,) = repos._configured_from_env(settings, {})
    assert cfg.scip_extra_producers == ("typescript",)
    assert cfg.scip_excluded_producers == ("clang", "go")
    assert cfg.scip_ts_projects == ("frontend", "sdk/typescript")


def test_a_tier_spelled_as_its_tool_is_that_tier(monkeypatch) -> None:
    """An entry may spell a tier as its tool or in capitals. Loaded, it names the tier: the
    TypeScript worker owns it with an empty published tree, it works in the entry's own
    checkout, and the lists read the same way. A producer that names no tier stays the opt
    out it is."""
    from server.code.domain.index import repos
    from server.settings import settings

    entries = [
        {
            "namespace": "code-x",
            "org": "o",
            "repo": "o/x",
            "scip_producer": "scip-typescript",
            "scip_extra_producers": ["SCIP-GO"],
            "scip_excluded_producers": ["scip-python"],
        },
        {"namespace": "code-y", "org": "o", "repo": "o/y", "scip_producer": "none"},
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    ts, off = repos._configured_from_env(settings, {})
    assert (ts.scip_producer, ts.scip_extra_producers, ts.scip_excluded_producers) == (
        "typescript",
        ("go",),
        ("python",),
    )
    assert asyncio.run(worker_owns(_tree(), ts, "typescript")) is True
    assert checkout_for(ts, "typescript") == ts.scip_checkout_dir
    assert off.scip_producer == "none"
    assert not asyncio.run(worker_owns(_tree("pyproject.toml"), off, "python"))
    assert _cfg(scip_producer="C++").scip_producer == "clang"  # a registry row, a test config


@pytest.mark.parametrize(
    ("producer", "path", "owned"),
    [
        ("typescript", "integrations/plugin/bin/a.mjs", True),
        ("typescript", "server/a.py", False),
        ("scip-python", "server/a.py", True),
        ("python", "frontend/src/App.tsx", False),
        ("clang", "src/Core/Settings.h", True),
        ("go", "cmd/main.go", True),
    ],
)
def test_a_producer_owns_its_languages_paths(producer: str, path: str, owned: bool) -> None:
    assert owns_path(producer, path) is owned


def test_only_projects_with_a_package_manifest_need_installing(tmp_path: Path) -> None:
    from server.code.app.index.typescript_dependencies import install_roots

    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package-lock.json").write_text("{}")
    (tmp_path / "frontend" / "package.json").write_text("{}")
    (tmp_path / "plugin").mkdir()
    roots = install_roots(tmp_path, ("frontend", "plugin"))
    assert roots == [tmp_path / "frontend"]
    assert install_roots(tmp_path, ()) == []


def test_named_projects_in_a_workspace_are_installed_from_the_root(tmp_path: Path) -> None:
    from server.code.app.index.typescript_dependencies import install_roots

    (tmp_path / "package.json").write_text('{"workspaces": ["packages/*"]}')
    assert install_roots(tmp_path, ("packages/app", "packages/lib")) == [tmp_path]
