"""scripts/release/reviewed_notes.sh, which reads the merged release pull
request's notes for release.yml, run with a stub `gh` (which applies the
script's own `--jq` filter) and `git`."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/release/reviewed_notes.sh"
JOBS = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]
NOTES = "### Highlights\n\n- One thing.\n"
SECTION = f"## Release notes for v1.4.0\n\n{NOTES}\n<!-- end release notes -->"
TEMPLATE = "\n\n### Tests\n\nRan the tests.\n\n### Checklist\n\n- [x] Signed off.\n"
CALL = (
    'scripts/release/reviewed_notes.sh "${VERSION%%-*}" "$PRERELEASE" '
    '"$RUNNER_TEMP/reviewed-release-notes.md"'
)

pytestmark = pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("jq")), reason="the script runs under bash with jq"
)


def run_script(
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
    out = tmp / "notes.md"
    done = subprocess.run(
        ["bash", str(SCRIPT), "1.4.0", prerelease, str(out)],
        env={
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "ClickHouse/loom",
            "TMPDIR": str(tmp),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return done, out.read_text()


def test_the_notes_end_at_the_marker_and_leave_the_template_after_it_out(tmp_path: Path) -> None:
    done, notes = run_script(tmp_path, f"### Why\n\nA release.\n\n{SECTION}{TEMPLATE}")
    assert done.returncode == 0, done.stdout
    assert notes == f"\n{NOTES}\n"


def test_a_body_with_crlf_line_ends_reads_the_same_notes(tmp_path: Path) -> None:
    done, notes = run_script(tmp_path, (SECTION + TEMPLATE).replace("\n", "\r\n"))
    assert done.returncode == 0, done.stdout
    assert notes == f"\n{NOTES}\n"


def test_a_long_body_after_the_marker_is_read_from_a_file(tmp_path: Path) -> None:
    """awk stops at the marker; the body is a file, so no writer is left to fail."""
    done, notes = run_script(tmp_path, SECTION + TEMPLATE * 20_000)
    assert done.returncode == 0, done.stderr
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
    final, notes = run_script(tmp_path / "final", body, title=title, in_history=in_history)
    assert final.returncode == 1
    assert "::error::No reviewed release notes for v1.4.0" in final.stdout
    assert notes == ""
    candidate, notes = run_script(
        tmp_path / "rc", body, title=title, in_history=in_history, prerelease="true"
    )
    assert candidate.returncode == 0, candidate.stdout
    assert "::warning::No reviewed release notes for v1.4.0" in candidate.stdout
    assert notes == ""


def test_a_tags_first_run_checks_the_notes_before_any_image_is_tagged() -> None:
    """The version job runs before every build and tag job; a dispatch on the
    tag (a recovery) skips the check, and github-release reads the notes."""
    (early,) = [s for s in JOBS["version"]["steps"] if s.get("run") == CALL]
    assert early["if"] == "github.event_name == 'push'"
    assert JOBS["version"]["permissions"]["pull-requests"] == "read"
    (read,) = [s for s in JOBS["github-release"]["steps"] if s.get("run") == CALL]
    assert read["if"] == "steps.existing.outputs.release == 'false'"


def test_the_release_takes_the_reviewed_notes_only_when_there_are_some() -> None:
    (create,) = [
        s
        for s in JOBS["github-release"]["steps"]
        if s.get("name") == "Create or update the release with notes and files"
    ]
    notes = re.escape('"$RUNNER_TEMP/reviewed-release-notes.md"')
    assert re.search(
        rf"if \[ -s {notes} \]; then\s+notes\+=\(--notes-file {notes}\)", create["run"]
    )
    assert create["run"].count("--notes-file") == 1
