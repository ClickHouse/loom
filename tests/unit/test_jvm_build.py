"""jvm_build.py: a repository job shares one Maven local repository, mounts
the whole checkout (a module build reads its parent pom), and reports the
merged compiler output when a build fails."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "jvm_build.py"


def _run(tmp_path: Path, *command: str, extra_env: dict[str, str] | None = None):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").mkdir()
    work = tmp_path / "work"
    work.mkdir()
    env = {
        "PATH": "/usr/bin:/bin",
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
    done = _run(
        tmp_path,
        sys.executable,
        "-c",
        "import os, sys; sys.exit(0 if '/custom/m2' in os.environ.get('MAVEN_OPTS','') else 3)",
        extra_env={"MAVEN_OPTS": "-Dmaven.repo.local=/custom/m2"},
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
