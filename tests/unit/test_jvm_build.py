"""jvm_build.py: a repository job shares one Maven local repository, mounts
the whole checkout (a module build reads its parent pom), and reports the
merged compiler output when a build fails."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "jvm_build.py"

_SPEC = importlib.util.spec_from_file_location("jvm_build_under_test", _SCRIPT)
assert _SPEC and _SPEC.loader
_jvm_build = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _jvm_build
_SPEC.loader.exec_module(_jvm_build)


def _run(tmp_path: Path, *command: str, extra_env: dict[str, str] | None = None):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").mkdir()
    work = tmp_path / "work"
    work.mkdir()
    env = {
        "PATH": "",  # no bwrap on PATH: keep this unit test off the real sandbox
        "HOME": str(tmp_path),
        "MAVEN_OPTS": "",
        "LOOM_ENV_FILE": "",
        **(extra_env or {}),
    }
    return subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "--cwd",
            str(checkout),
            "--checkout",
            str(checkout),
            "--writable",
            str(work),
            "--m2",
            str(work / "m2"),
            "--timeout",
            "30",
            "--",
            *command,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_a_build_sees_the_shared_maven_repository(tmp_path: Path) -> None:
    done = _run(
        tmp_path,
        sys.executable,
        "-c",
        "import os, sys; sys.exit(0 if '-Dmaven.repo.local=' in os.environ.get('MAVEN_OPTS','') else 3)",
    )
    assert done.returncode == 0, done.stderr


def test_an_operators_maven_opts_win_over_the_pass_cache(tmp_path: Path) -> None:
    cache = tmp_path / "operator-m2"
    cache.mkdir()
    done = _run(
        tmp_path,
        sys.executable,
        "-c",
        "import os, sys; sys.exit(0 if 'operator-m2' in os.environ.get('MAVEN_OPTS','') else 3)",
        extra_env={"MAVEN_OPTS": f"-Dmaven.repo.local={cache}"},
    )
    assert done.returncode == 0, done.stderr


def test_a_failed_build_reports_its_diagnostic(tmp_path: Path) -> None:
    done = _run(
        tmp_path,
        sys.executable,
        "-c",
        "import sys; print('compiler: cannot resolve sibling artifact', file=sys.stderr); sys.exit(1)",
    )
    assert done.returncode != 0
    assert "cannot resolve sibling artifact" in done.stderr


def _module_args(
    tmp_path: Path, maven_opts: str, *extra: str, mounts: str = "writable"
) -> list[str]:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").mkdir()
    work = tmp_path / "work"
    work.mkdir()
    captured: dict = {}

    def fake_run_job(argv, **kwargs):
        captured.update(kwargs)

        class Result:
            returncode = 0
            stdout = b""
            stderr = b""

        async def done():
            return Result()

        return done()

    with (
        patch.dict("os.environ", {"MAVEN_OPTS": maven_opts, "LOOM_ENV_FILE": ""}, clear=False),
        patch("server.code.app.index.sandbox.run_job", fake_run_job),
        patch("server.code.app.index.sandbox.sandbox_available", lambda: True),
        patch("server.settings.settings.code_sandbox_required", False),
        patch.object(
            sys,
            "argv",
            [
                "jvm_build.py",
                "--cwd",
                str(checkout),
                "--checkout",
                str(checkout),
                "--writable",
                str(work),
                "--m2",
                str(work / "m2"),
                *extra,
                "--",
                "true",
            ],
        ),
    ):
        assert _jvm_build.main() == 0
    return [str(p) for p in captured.get(mounts, [])]


def test_the_operator_maven_cache_is_mounted_in_the_sandbox(tmp_path: Path) -> None:
    cache = tmp_path / "operator-cache"
    cache.mkdir()
    paths = _module_args(tmp_path, f"-Dmaven.repo.local={cache}")
    assert str(cache) in paths


def test_the_pass_cache_is_mounted_when_no_operator_override(tmp_path: Path) -> None:
    paths = _module_args(tmp_path, "")
    assert str(tmp_path / "work" / "m2") in paths


def test_the_repository_a_worktree_names_is_mounted_read_only(tmp_path: Path) -> None:
    """The harness builds a worktree whose `.git` names the checkout's repository: the
    build reads it and never writes it."""
    repo = tmp_path / "checkout-repo.git"
    readonly = _module_args(tmp_path, "", "--readonly", str(repo), mounts="readonly")
    assert str(repo) in readonly
    assert str(tmp_path / "checkout" / ".git") in readonly
    again = tmp_path / "again"
    again.mkdir()
    assert str(repo) not in _module_args(again, "", "--readonly", str(repo))


def test_a_first_time_operator_cache_is_created_before_the_bind(tmp_path: Path) -> None:
    cache = tmp_path / "not-created-yet" / "m2"
    done = _run(
        tmp_path,
        sys.executable,
        "-c",
        "import sys; sys.exit(0)",
        extra_env={"MAVEN_OPTS": f"-Dmaven.repo.local={cache}"},
    )
    assert done.returncode == 0, done.stderr
    assert cache.is_dir()  # jvm_build.py created it so bwrap can bind it
