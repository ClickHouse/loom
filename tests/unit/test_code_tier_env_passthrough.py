"""`code_tier_env_passthrough` names the worker variables a compiler tier forwards into
the harness and dependency-install environment of an operator's entry. A self-registered
entry gets none: an org member chose its repository, whose files would read them. A
forwarded value the job prints is masked before the server logs or records its output."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app import index_status
from server.code.app.index import compiler_tier, sandbox, scip_full, typescript_dependencies
from server.code.app.index import tier_health as recorder
from server.code.domain.index import tier_health
from server.code.workers import scip_delta as code_scip_delta
from server.code.workers import scip_ts_delta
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


# A forwarded value no credential pattern of the tier-health redactor knows.
_FORWARDED = "plain-forwarded-value-4f9c2"


class _StateRepo:
    """The entry's state rows, as `tier_health.record` reads and writes them."""

    def __init__(self) -> None:
        self.state: dict[str, str] = {}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def set_state(self, org: str, ns: str, key: str, value: str, *, detail: str = "") -> None:
        self.state[key] = value


def _printing_tool(directory: Path, name: str) -> Path:
    """An executable that prints the forwarded value inside a line and fails."""
    directory.mkdir(exist_ok=True)
    tool = directory / name
    tool.write_text('#!/bin/sh\necho "npm error 401 Unauthorized, token $NPM_TOKEN"\nexit 1\n')
    tool.chmod(0o755)
    return tool


async def test_a_forwarded_value_the_installer_prints_is_in_no_log_record_or_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("NPM_TOKEN", _FORWARDED)
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")
    (checkout / "package.json").write_text('{"name":"smoke","version":"1.0.0"}')
    (checkout / "package-lock.json").write_text("{}")
    tools = _printing_tool(tmp_path / "bin", "npm").parent
    env = {
        **compiler_tier.passthrough_env(repo_config()),
        "PATH": f"{tools}:{os.defpath}",
        "HOME": str(tmp_path),
    }
    repo: Any = _StateRepo()
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as failed:
        await typescript_dependencies.prepare_dependencies(checkout, (), env)
    await recorder.record(repo, "o", "ns", scip_ts_delta.PRODUCER, failed.value)
    stored = repo.state[tier_health.state_key(scip_ts_delta.PRODUCER)]
    state = {key: {"value": value} for key, value in repo.state.items()}
    status = index_status.tier_health_rows(state, {})
    assert "401 Unauthorized, token" in caplog.text and "401 Unauthorized, token" in stored
    assert [row.tier for row in status] == [scip_ts_delta.PRODUCER]
    for seen in (caplog.text, stored, status[0].error):
        assert _FORWARDED not in seen


async def test_a_forwarded_value_a_compiler_harness_prints_is_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NPM_TOKEN", _FORWARDED)
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")
    harness = _printing_tool(tmp_path / "harness", "run.sh")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    env = {**compiler_tier.passthrough_env(repo_config()), "PATH": os.defpath}
    returncode, output = await compiler_tier.run_harness(
        harness, checkout, [], env, out_dir=out_dir, timeout_s=60, readonly=[harness.parent]
    )
    assert returncode == 1 and "401 Unauthorized, token" in output
    assert _FORWARDED not in output


async def test_a_sandboxed_job_is_masked_as_well(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NPM_TOKEN", _FORWARDED)
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN")
    printed = f"npm error 401 Unauthorized, token {_FORWARDED}\n".encode()
    monkeypatch.setattr(sandbox, "sandbox_available", lambda: True)
    monkeypatch.setattr(
        sandbox, "run_sandboxed", AsyncMock(return_value=sandbox.JobResult(1, printed, b""))
    )
    done = await sandbox.run_job(
        ["npm", "ci"], env={"NPM_TOKEN": _FORWARDED}, timeout_s=1, merge_stderr=True
    )
    assert done.stdout == b"npm error 401 Unauthorized, token " + sandbox.FORWARDED_MASK + b"\n"


def test_only_the_worker_values_of_named_variables_are_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NPM_TOKEN", _FORWARDED)
    monkeypatch.setenv("SHORT_TOKEN", "1234567")
    monkeypatch.setenv("PATH", "/the/workers/own/path")
    monkeypatch.setenv("OTHER_TOKEN", "not-a-named-variable")
    monkeypatch.setattr(
        compiler_tier.settings, "code_tier_env_passthrough", "NPM_TOKEN,SHORT_TOKEN,PATH"
    )
    env = {
        "NPM_TOKEN": _FORWARDED,
        "SHORT_TOKEN": "1234567",  # shorter than the floor: masking it would mask any 1234567
        "PATH": "/usr/bin:/bin",  # the tier's own value, not the worker's
        "OTHER_TOKEN": "not-a-named-variable",
    }
    assert compiler_tier.forwarded_values(env) == (_FORWARDED.encode(),)
    monkeypatch.setattr(compiler_tier.settings, "code_tier_env_passthrough", "")
    assert compiler_tier.forwarded_values(env) == ()
