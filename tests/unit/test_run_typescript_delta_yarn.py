"""run_typescript_delta.sh gives scip-typescript the shipped modern Yarn as `yarn` for a
modern-Yarn workspace, with the repository's yarnPath and rc file ignored, and leaves a
Yarn classic workspace on the `yarn` it found. scip-typescript, both Yarns and the
converter are stubs; git runs for real."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "run_typescript_delta.sh"
)

# Records the `yarn` scip-typescript would list the workspaces with.
_FAKE_SCIP = """#!/usr/bin/env bash
echo "yarn=$(yarn) ignore_path=${YARN_IGNORE_PATH-} scripts=${YARN_ENABLE_SCRIPTS-}\
 rc=${YARN_RC_FILENAME-}" >>"$CALLS"
while [[ $# -gt 0 ]]; do [[ "$1" == "--output" ]] && : >"$2"; shift; done
"""

_FAKE_PYTHON = """#!/usr/bin/env bash
case "${1-}" in
  *scip_merge_indexes.py|*scip_ts_projects.py) exec "$REAL_PYTHON" "$@" ;;
esac
while [[ $# -gt 0 ]]; do [[ "$1" == "--dry-run" ]] && echo '{}' >"$2"; shift; done
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.mark.parametrize(
    ("lockfile", "projects", "yarn"),
    [
        ("__metadata:\n  version: 10\n", None, "modern"),
        ("# yarn lockfile v1\n", None, "classic"),
        # Named projects pass no workspace flag, so scip-typescript never runs yarn.
        ("__metadata:\n  version: 10\n", "pkgs/a", "classic"),
    ],
)
def test_a_yarn_workspace_is_listed_with_the_yarn_its_lockfile_needs(
    tmp_path: Path, lockfile: str, projects: str | None, yarn: str
) -> None:
    repo = tmp_path / "repo"
    for rel, text in {
        "package.json": '{"name": "root", "private": true, "workspaces": ["pkgs/*"]}',
        "yarn.lock": lockfile,
        "pkgs/a/package.json": '{"name": "a"}',
        "pkgs/a/tsconfig.json": "{}",
        "pkgs/a/index.ts": "export const a = 1;\n",
    }.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {
        "scip-typescript": _FAKE_SCIP,
        "python": _FAKE_PYTHON,
        "yarn": "#!/bin/sh\necho classic\n",
        "yarn-modern": "#!/bin/sh\necho modern\n",
    }.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    calls = tmp_path / "calls"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CALLS": str(calls),
        "DELTA_OUT": str(tmp_path / "delta.json"),
        "PYTHON": str(bin_dir / "python"),
        "REAL_PYTHON": shutil.which("python3") or "python3",
        "SCIP_TYPESCRIPT": str(bin_dir / "scip-typescript"),
    }
    for name in ("YARN_IGNORE_PATH", "YARN_ENABLE_SCRIPTS", "YARN_RC_FILENAME"):
        env.pop(name, None)
    if projects is not None:
        env["SCIP_TS_PROJECTS"] = projects
    result = subprocess.run(
        ["bash", str(_SCRIPT), str(repo), "--full", head], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    [line] = calls.read_text().splitlines()
    assert line.startswith(f"yarn={yarn} ")
    if yarn == "modern":
        assert "ignore_path=true scripts=false rc=.loom-indexer-tmp." in line
    else:
        assert line.endswith("ignore_path= scripts= rc=")
