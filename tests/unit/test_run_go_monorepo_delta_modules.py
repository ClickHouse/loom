"""run_go_monorepo_delta.sh enumerates module directories losslessly.

A directory whose name ends in a newline is a module like any other: `$(dirname ...)`
drops that newline, the module's `cd` misses, and the worker advances the watermark with
no delta for it. The selected modules reach the harness NUL-separated for the same
reason: a newline-joined variable cannot carry such a directory. go, scip-go and the
converter are stubs; git runs for real.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from server.code.app.index.output_mask import Unmasked

_SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "run_go_monorepo_delta.sh"
)

_FAKE_GO = """#!/usr/bin/env bash
# `go mod download` fails in the directory GO_FAILS_AT names, when one is set.
if [[ -n "${GO_FAILS_AT:-}" && "$PWD" == *"$GO_FAILS_AT" ]]; then
  echo "dial tcp: connection refused"
  exit 1
fi
exit 0
"""

_FAKE_SCIP_GO = """#!/usr/bin/env bash
# The directory the indexer ran in, NUL-separated: a module name may hold any byte.
printf '%s\\0' "$PWD" >>"$INDEXED"
while [[ $# -gt 0 ]]; do [[ "$1" == --output ]] && : >"$2"; shift; done
"""

_FAKE_PYTHON = """#!/usr/bin/env bash
# The converter's last argument is the delta it writes.
printf '{}\\n' >"${!#}"
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path, members: list[str]) -> Path:
    repo = tmp_path / "repo"
    for member in members:
        root = repo / member if member else repo
        root.mkdir(parents=True, exist_ok=True)
        (root / "go.mod").write_text("module example.com/x\n\ngo 1.22\n")
        (root / "main.go").write_text("package main\n\nfunc main() {}\n")
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def _run(
    tmp_path: Path, repo: Path, extra_env: dict[str, str] | None = None
) -> tuple[subprocess.CompletedProcess[str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (
        ("go", _FAKE_GO),
        ("scip-go", _FAKE_SCIP_GO),
        ("python", _FAKE_PYTHON),
    ):
        dest = bin_dir / name
        dest.write_text(body)
        dest.chmod(0o755)
    indexed = tmp_path / "indexed"
    indexed.unlink(missing_ok=True)
    out_dir = tmp_path / "deltas"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "INDEXED": str(indexed),
        "DELTA_OUT_DIR": str(out_dir),
        "PYTHON": str(bin_dir / "python"),
        "SCIP_GO": str(bin_dir / "scip-go"),
        "MIN_GO_FILES": "1",
        "JOBS": "1",
        **(extra_env or {}),
    }
    env.pop("MODULES", None)
    env.pop("MODULES_FILE", None)
    env.update(extra_env or {})
    proc = subprocess.run(
        ["bash", str(_SCRIPT), str(repo), "--full", _git(repo, "rev-parse", "HEAD")],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    return proc, indexed


def _indexed_dirs(indexed: Path, repo: Path) -> list[str]:
    """The directories scip-go ran in, relative to the checkout: a module the harness
    never reached is one this list lacks, and a name cut at a newline names a directory
    git does not hold."""
    if not indexed.exists():
        return []
    dirs = []
    for raw in indexed.read_bytes().split(b"\0"):
        if not raw:
            continue
        dirs.append(os.path.relpath(os.fsdecode(raw), str(repo)))
    return sorted(dirs)


def test_a_module_directory_ending_in_a_newline_is_indexed(tmp_path: Path) -> None:
    """`${m%/*}` keeps the newline `$(dirname ...)` strips: the module is indexed, not
    skipped, and the pass writes its delta."""
    weird = "svc/e\n"
    repo = _repo(tmp_path, ["", "svc/api", weird])
    proc, indexed = _run(tmp_path, repo)
    assert proc.returncode == 0, proc.stderr
    assert _indexed_dirs(indexed, repo) == [".", "svc/api", weird]
    assert (tmp_path / "deltas" / "svc__e\n.json").exists()


def test_selected_modules_reach_the_harness_nul_separated(tmp_path: Path) -> None:
    """The worker's list arrives in a NUL-separated file: a newline-joined `MODULES`
    cannot carry a directory that ends in a newline, so the harness reads none of the
    module and the worker advances the watermark without its delta."""
    weird = "svc/e\n"
    repo = _repo(tmp_path, ["", "svc/api", weird])
    modules = tmp_path / "selected"
    modules.write_bytes(b"svc/api\0" + weird.encode() + b"\0")
    proc, indexed = _run(tmp_path, repo, {"MODULES_FILE": str(modules)})
    assert proc.returncode == 0, proc.stderr
    assert _indexed_dirs(indexed, repo) == ["svc/api", weird]


@pytest.mark.parametrize("weird", ["svc/e\n", "svc/b\\n", "svc/c\r\\"])
def test_a_failed_module_directory_is_named_whole(tmp_path: Path, weird: str) -> None:
    """The failure line is one line whatever the directory holds: the worker reads the
    module from it to record the failure and keep its retry, and a name cut at a
    newline is none of the run's modules, so the watermark would advance past it. A
    backslash is written as one too, so `b\\n` and a newline stay two modules."""
    repo = _repo(tmp_path, ["svc/api", weird])
    proc, _ = _run(tmp_path, repo, {"GO_FAILS_AT": weird.rsplit("/", 1)[1]})
    assert proc.returncode == 0, proc.stderr
    printed = Unmasked((proc.stdout + proc.stderr).encode())
    broken, unreachable = printed.module_dirs()
    assert (broken, unreachable) == ([weird], [])
    shown_broken, _ = printed.module_failures()
    assert len(shown_broken) == 1
    assert "connection refused" in shown_broken[0]
