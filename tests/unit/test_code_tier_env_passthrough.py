"""`code_tier_env_passthrough` names the worker variables a compiler tier forwards into
the harness and dependency-install environment of an operator's entry. A self-registered
entry gets none: an org member chose its repository, whose files would read them."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import compiler_tier, scip_full
from server.code.workers import scip_delta as code_scip_delta
from tests.unit.code_fixtures import repo_config
from tests.unit.git_repo import git


def test_nothing_is_forwarded_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NPM_TOKEN", "t0k")
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "")
    assert compiler_tier.passthrough_env(repo_config()) == {}


def test_only_the_named_variables_that_are_set_are_forwarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NPM_TOKEN", "t0k")
    monkeypatch.setenv("YARN_NPM_AUTH_TOKEN", "y4rn")
    monkeypatch.setenv("OTHER_TOKEN", "nope")
    monkeypatch.delenv("UNSET_VARIABLE", raising=False)
    monkeypatch.setattr(
        compiler_tier.settings,
        "code_tier_env_passthrough",
        " NPM_TOKEN, ,YARN_NPM_AUTH_TOKEN,UNSET_VARIABLE,",
    )
    assert compiler_tier.passthrough_env(repo_config()) == {
        "NPM_TOKEN": "t0k",
        "YARN_NPM_AUTH_TOKEN": "y4rn",
    }


def test_a_self_registered_entry_gets_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NPM_TOKEN", "t0k")
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN")
    assert compiler_tier.passthrough_env(repo_config(source="config")) == {"NPM_TOKEN": "t0k"}
    assert compiler_tier.passthrough_env(repo_config(source="registry")) == {}


async def test_the_full_index_harness_forwards_them_and_keeps_its_own_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NPM_TOKEN", "t0k")
    monkeypatch.setenv("OTHER_TOKEN", "nope")
    monkeypatch.setenv("PATH", "/somewhere/else")
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN,PATH")
    run = AsyncMock(return_value=(0, ""))
    monkeypatch.setattr(compiler_tier, "run_harness", run)
    await scip_full.run_full_harness(
        tmp_path, tmp_path / "scip-clang", tmp_path / "delta.json", cfg=repo_config(), timeout_s=1
    )
    env = run.await_args.args[3]
    assert env["NPM_TOKEN"] == "t0k"
    assert "OTHER_TOKEN" not in env
    assert env["PATH"] == "/usr/bin:/bin:/usr/local/bin"
    await scip_full.run_full_harness(
        tmp_path,
        tmp_path / "scip-clang",
        tmp_path / "delta.json",
        cfg=repo_config(source="registry"),
        timeout_s=1,
    )
    assert "NPM_TOKEN" not in run.await_args.args[3]


class _Repo:
    async def get_state(self, org: str, ns: str, key: str) -> str:
        return {"git_head": "b" * 40, "scip_commit": "a" * 40}.get(key, "")


async def _cpp_delta_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> dict[str, str]:
    """The environment the C++ delta tier hands its harness for an entry from `source`."""
    git(tmp_path, "init", "-q")
    clang = tmp_path / "scip-clang"
    clang.write_text("")
    monkeypatch.setattr(code_scip_delta.settings, "code_scip_clang_path", str(clang))
    monkeypatch.setattr(code_scip_delta, "git", AsyncMock(return_value=None))
    monkeypatch.setenv("NPM_TOKEN", "t0k")
    monkeypatch.setenv("OTHER_TOKEN", "nope")
    monkeypatch.setattr(code_scip_delta.settings, "code_tier_env_passthrough", "NPM_TOKEN,PYTHON")
    run = AsyncMock(return_value=(1, "stop"))
    monkeypatch.setattr(code_scip_delta, "run_harness", run)
    monkeypatch.setenv("PYTHON", "/not/the/tiers/python")
    cfg = repo_config(
        org="o",
        namespace="ns",
        scip_checkout_dir=str(tmp_path),
        git_dir=str(tmp_path),
        source=source,
    )
    repo: Any = _Repo()
    with pytest.raises(Exception):  # noqa: B017 — the stub harness fails; only its env is read
        await code_scip_delta._run_repo(repo, cfg, code_scip_delta.CodeScipDeltaResult())
    env: dict[str, str] = run.await_args.args[3]
    return env


async def test_the_cpp_delta_harness_forwards_them_and_keeps_its_own_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await _cpp_delta_env(tmp_path, monkeypatch, "config")
    assert env["NPM_TOKEN"] == "t0k"
    assert "OTHER_TOKEN" not in env
    assert env["PYTHON"] != "/not/the/tiers/python"


async def test_the_cpp_delta_harness_gives_a_self_registered_entry_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await _cpp_delta_env(tmp_path, monkeypatch, "registry")
    assert "NPM_TOKEN" not in env
