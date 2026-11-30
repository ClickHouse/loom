"""run_typescript_delta.sh expands an umbrella root and indexes only the
projects touched by a delta. scip-typescript and the converter are stubs."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

_SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "run_typescript_delta.sh"
)

_FAKE_SCIP = """#!/usr/bin/env bash
echo "args $*" >>"$CALLS"
while [[ $# -gt 0 ]]; do [[ "$1" == "--output" ]] && : >"$2"; shift; done
"""

_FAKE_PYTHON = """#!/usr/bin/env bash
# Forward discover/filter to the real helper; stub only the converter.
if [[ "${1-}" == *scip_ts_projects.py ]]; then
  exec "$REAL_PYTHON" "$@"
fi
while [[ $# -gt 0 ]]; do [[ "$1" == "--dry-run" ]] && echo '{}' >"$2"; shift; done
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def _run(tmp_path: Path, repo: Path, base: str, head: str) -> str:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    calls = tmp_path / "calls"
    for name, body in (("scip-typescript", _FAKE_SCIP), ("python", _FAKE_PYTHON)):
        dest = bin_dir / name
        dest.write_text(body)
        dest.chmod(0o755)
    import shutil

    # The wrapper must call the real helper; record its path.
    env = {
        **os.environ,
        "CALLS": str(calls),
        "DELTA_OUT": str(tmp_path / "delta.json"),
        "PYTHON": str(bin_dir / "python"),
        "REAL_PYTHON": shutil.which("python3") or "python3",
        "SCIP_TYPESCRIPT": str(bin_dir / "scip-typescript"),
    }
    # Don't leak a parent SCIP_TS_PROJECTS into the test.
    env.pop("SCIP_TS_PROJECTS", None)
    subprocess.run(
        ["bash", str(_SCRIPT), str(repo), base, head],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return calls.read_text() if calls.exists() else ""


def test_umbrella_root_is_indexed_as_member_projects(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    args = next(line for line in log.splitlines() if line.startswith("args ")).split()
    assert args[1:4] == ["index", "packages/app", "packages/lib"]
    assert "--pnpm-workspaces" not in args
    assert "--infer-tsconfig" not in args


def test_delta_indexes_only_the_project_that_changed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "touch app")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    args = next(line for line in log.splitlines() if line.startswith("args ")).split()
    assert "packages/app" in args
    assert "packages/lib" not in args


def test_delta_with_shared_config_indexes_every_member(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "package.json").write_text('{"name": "root", "private": true}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add package")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    (repo / "package.json").write_text('{"name": "root", "private": true, "version": "1.0.0"}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "app and package")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    args = next(line for line in log.splitlines() if line.startswith("args ")).split()
    assert args[1:4] == ["index", "packages/app", "packages/lib"]


def test_inline_jsonc_umbrella_is_expanded(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "tsconfig.json").write_text(
        """{
  "files": [], // solution-style
  "compilerOptions": { "paths": { "@/*": ["./src/*"] } },
  "references": [
    { "path": "packages/app" },
    { "path": "packages/lib" },
  ],
}
"""
    )
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "jsonc root")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    args = next(line for line in log.splitlines() if line.startswith("args ")).split()
    assert args[1:4] == ["index", "packages/app", "packages/lib"]


def test_explicit_tsconfig_file_is_passed_to_the_indexer(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app/tsconfig.build.json"}]}
        ),
        "packages/app/tsconfig.build.json": json.dumps(
            {"include": ["src/index.ts"], "compilerOptions": {"strict": True}}
        ),
        "packages/app/src/index.ts": "export const a = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    args = next(line for line in log.splitlines() if line.startswith("args ")).split()
    assert "packages/app/tsconfig.build.json" in args
    assert "packages/app/tsconfig.scip.json" not in args
    assert not (repo / "packages/app/tsconfig.scip.json").exists()


def test_delta_with_owned_and_unowned_typescript_indexes_every_member(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "outside.ts").write_text("export const o = 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "outside")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    (repo / "outside.ts").write_text("export const o = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "mixed")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    args = next(line for line in log.splitlines() if line.startswith("args ")).split()
    assert args[1:4] == ["index", "packages/app", "packages/lib"]
