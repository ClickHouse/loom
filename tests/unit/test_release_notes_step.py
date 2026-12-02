"""release.yml's step that reads the merged release pull request's notes, run as
written with a stub `gh` (which applies the step's own `--jq` filter) and `git`."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
STEPS = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"][
    "github-release"
]["steps"]
SCRIPT = next(s for s in STEPS if s.get("name") == "Read the reviewed release notes")["run"]
NOTES = "### Highlights\n\n- One thing.\n"
SECTION = f"## Release notes for v1.4.0\n\n{NOTES}\n<!-- end release notes -->"
TEMPLATE = "\n\n### Tests\n\nRan the tests.\n\n### Checklist\n\n- [x] Signed off.\n"

pytestmark = pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("jq")), reason="the step runs under bash with jq"
)


def run_step(
    tmp: Path,
    body: str,
    *,
    title: str = "Release 1.4.0",
    prerelease: str = "false",
    in_history: bool = True,
) -> tuple[subprocess.CompletedProcess[str], str]:
    stubs = tmp / "bin"
    stubs.mkdir(parents=True)
    pulls = tmp / "pulls.json"
    pulls.write_text(json.dumps([{"title": title, "body": body, "mergeCommit": {"oid": "a" * 40}}]))
    gh = 'while [ $# -gt 0 ]; do [ "$1" = --jq ] && { shift; f=$1; }; shift; done\n'
    (stubs / "gh").write_text(f'#!/bin/sh\n{gh}jq -c "$f" "{pulls}"\n')
    (stubs / "git").write_text(f"#!/bin/sh\nexit {0 if in_history else 1}\n")
    for stub in ("gh", "git"):
        (stubs / stub).chmod(0o755)
    env = {
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "GH_TOKEN": "token",
        "GITHUB_REPOSITORY": "ClickHouse/loom",
        "RUNNER_TEMP": str(tmp),
        "VERSION": "1.4.0-rc.1" if prerelease == "true" else "1.4.0",
        "PRERELEASE": prerelease,
    }
    done = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", SCRIPT],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return done, (tmp / "reviewed-release-notes.md").read_text()


def test_the_notes_end_at_the_marker_and_leave_the_template_after_it_out(tmp_path: Path) -> None:
    done, notes = run_step(tmp_path, f"### Why\n\nA release.\n\n{SECTION}{TEMPLATE}")
    assert done.returncode == 0, done.stdout
    assert notes == f"\n{NOTES}\n"


def test_a_body_with_crlf_line_ends_reads_the_same_notes(tmp_path: Path) -> None:
    done, notes = run_step(tmp_path, (SECTION + TEMPLATE).replace("\n", "\r\n"))
    assert done.returncode == 0, done.stdout
    assert notes == f"\n{NOTES}\n"


@pytest.mark.parametrize(
    ("body", "title", "in_history"),
    [
        (SECTION.removesuffix("<!-- end release notes -->") + TEMPLATE, "Release 1.4.0", True),
        (SECTION, "Release 1.4.0 (notes)", True),
        (SECTION, "Release 1.4.0", False),
    ],
    ids=["no end marker", "another title", "merged outside the tag's history"],
)
def test_a_final_without_reviewed_notes_fails_and_a_candidate_warns(
    tmp_path: Path, body: str, title: str, in_history: bool
) -> None:
    final, notes = run_step(tmp_path / "final", body, title=title, in_history=in_history)
    assert final.returncode == 1
    assert "::error::No reviewed release notes for v1.4.0" in final.stdout
    assert notes == ""
    candidate, notes = run_step(
        tmp_path / "rc", body, title=title, in_history=in_history, prerelease="true"
    )
    assert candidate.returncode == 0, candidate.stdout
    assert "::warning::No reviewed release notes for v1.4.0" in candidate.stdout
    assert notes == ""
