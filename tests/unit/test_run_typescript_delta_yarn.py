"""run_typescript_delta.sh gives scip-typescript the shipped modern Yarn as `yarn` for a
modern-Yarn workspace, with the Yarn settings that ignore the repository's yarnPath and rc
file, and leaves a Yarn classic workspace on the `yarn` it found. scip-typescript, both
Yarns and the converter are stubs; git runs for real. The Docker smoke runs the shipped
modern Yarn over a committed yarnPath and rc plugin."""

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
echo "yarn=$(yarn) ignore_path=${YARN_IGNORE_PATH-}\
 rc=${YARN_RC_FILENAME-} work=${TMPDIR##*/}" >>"$CALLS"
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


def _workspace(
    tmp_path: Path, lockfile: str, *, modern_yarn: bool = True
) -> tuple[Path, str, dict[str, str]]:
    """A committed yarn workspace, its head commit, and the harness environment over it."""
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
    stubs = {
        "scip-typescript": _FAKE_SCIP,
        "python": _FAKE_PYTHON,
        "yarn": "#!/bin/sh\necho classic\n",
    }
    if modern_yarn:
        stubs["yarn-modern"] = "#!/bin/sh\necho modern\n"
    for name, body in stubs.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    # A yarn-modern installed on this machine must not count, so every PATH directory that
    # holds one is dropped, with whatever else it holds.
    system = [
        p for p in os.environ["PATH"].split(os.pathsep) if not shutil.which("yarn-modern", path=p)
    ]
    env = {
        **os.environ,
        "PATH": os.pathsep.join([str(bin_dir), *system]),
        "CALLS": str(tmp_path / "calls"),
        "DELTA_OUT": str(tmp_path / "delta.json"),
        "PYTHON": str(bin_dir / "python"),
        "REAL_PYTHON": shutil.which("python3") or "python3",
        "SCIP_TYPESCRIPT": str(bin_dir / "scip-typescript"),
    }
    for name in ("YARN_IGNORE_PATH", "YARN_RC_FILENAME"):
        env.pop(name, None)
    return repo, head, env


def _run(repo: Path, base: str, head: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(_SCRIPT), str(repo), base, head], env=env, capture_output=True, text=True
    )


MODERN = "__metadata:\n  version: 10\n"


@pytest.mark.parametrize(
    ("lockfile", "projects", "modern_yarn", "expected"),
    [
        (MODERN, None, True, "yarn=modern ignore_path=1 rc=.loom-indexer-{work}.yml"),
        ("# yarn lockfile v1\n", None, True, "yarn=classic ignore_path=1 rc="),
        # A classic lockfile needs no yarn-modern.
        ("# yarn lockfile v1\n", None, False, "yarn=classic ignore_path=1 rc="),
        # Named projects pass no workspace flag, so scip-typescript never runs yarn.
        (MODERN, "pkgs/a", True, "yarn=classic ignore_path= rc="),
    ],
)
def test_a_yarn_workspace_is_listed_with_the_yarn_its_lockfile_needs(
    tmp_path: Path, lockfile: str, projects: str | None, modern_yarn: bool, expected: str
) -> None:
    repo, head, env = _workspace(tmp_path, lockfile, modern_yarn=modern_yarn)
    if projects is not None:
        env["SCIP_TS_PROJECTS"] = projects
    result = _run(repo, "--full", head, env)
    assert result.returncode == 0, result.stderr
    [line] = Path(env["CALLS"]).read_text().splitlines()
    settings, _, work = line.rpartition(" work=")
    assert settings == expected.format(work=work)


def test_a_modern_yarn_workspace_without_the_shipped_modern_yarn_stops_and_says_so(
    tmp_path: Path,
) -> None:
    repo, head, env = _workspace(tmp_path, MODERN, modern_yarn=False)
    result = _run(repo, "--full", head, env)
    assert result.returncode == 1
    assert "no yarn-modern on PATH, or the first one is not at an absolute path;" in result.stderr
    assert not Path(env["CALLS"]).exists(), "scip-typescript must not run"


def test_a_yarn_modern_found_through_a_relative_path_entry_stops_and_says_so(
    tmp_path: Path,
) -> None:
    repo, head, env = _workspace(tmp_path, MODERN)
    # The harness runs inside the checkout, so a relative entry is resolved there. An
    # absolute yarn-modern later on PATH does not make the first one usable.
    (repo / "relbin").mkdir()
    (repo / "relbin" / "yarn-modern").write_text("#!/bin/sh\necho modern\n")
    (repo / "relbin" / "yarn-modern").chmod(0o755)
    env["PATH"] = os.pathsep.join(["relbin", env["PATH"]])
    result = _run(repo, "--full", head, env)
    assert result.returncode == 1
    assert "the first one is not at an absolute path" in result.stderr
    assert not Path(env["CALLS"]).exists(), "scip-typescript must not run"


def test_a_delta_with_no_typescript_change_needs_no_modern_yarn(tmp_path: Path) -> None:
    repo, base, env = _workspace(tmp_path, MODERN, modern_yarn=False)
    (repo / "README.md").write_text("notes\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "docs")
    result = _run(repo, base, _git(repo, "rev-parse", "HEAD"), env)
    assert result.returncode == 0, result.stderr
    assert "no yarn-modern on PATH" not in result.stderr
    assert not Path(env["CALLS"]).exists(), "scip-typescript must not run"
