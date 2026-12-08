"""Publication tags select the independent package version without releasing the server."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("tag", "version", "accepted"),
    [
        ("n8n-v0.1.0", "0.1.0", True),
        ("n8n-v2.4.6", "2.4.6", True),
        ("n8n-v0.1.1", "0.1.0", False),
        ("n8n-v0.1.0-rc.1", "0.1.0", False),
        ("n8n-v0.1.0", "0.1.0-rc.1", False),
        ("n8n-v01.1.0", "01.1.0", False),
        ("v1.3.0", "0.1.0", True),
        ("v1.3.0", "0.1.0-rc.1", False),
        ("v1.3.0-rc.1", "0.1.0", False),
        ("n8n-v0.1.0; exit 0", "0.1.0", False),
    ],
)
def test_publication_tag_selects_a_stable_package(
    tmp_path: Path, tag: str, version: str, accepted: bool
) -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/n8n-publish.yml").read_text())
    guard = next(
        step["run"]
        for step in workflow["jobs"]["publish"]["steps"]
        if step.get("id") == "publication-tag"
    )
    (tmp_path / "package.json").write_text(json.dumps({"version": version}))
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", guard],
        cwd=tmp_path,
        env={**os.environ, "RELEASE_TAG": tag},
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert (result.returncode == 0) is accepted, result.stderr


_FAKE_NPM = """#!/bin/sh
# view succeeds once the version is in the fake registry; publish acts by $PUBLISH.
case "$1" in
  view) test -e "$REGISTRY/published" ;;
  publish)
    echo publish >> "$REGISTRY/calls"
    case "$PUBLISH" in
      ok) touch "$REGISTRY/published" ;;
      race) touch "$REGISTRY/published"; exit 1 ;;
      *) exit 1 ;;
    esac ;;
esac
"""


@pytest.mark.parametrize(
    ("already", "publish", "succeeds", "publishes"),
    [
        (True, "ok", True, False),
        (False, "ok", True, True),
        (False, "race", True, True),
        (False, "fail", False, True),
    ],
    ids=["already-published", "published", "lost-race", "refused"],
)
def test_publication_stops_once_the_version_is_published(
    tmp_path: Path, already: bool, publish: str, succeeds: bool, publishes: bool
) -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/n8n-publish.yml").read_text())
    step = next(
        step["run"]
        for step in workflow["jobs"]["publish"]["steps"]
        if step.get("name") == "Publish using the registered npm trusted publisher"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    npm = bin_dir / "npm"
    npm.write_text(_FAKE_NPM)
    npm.chmod(0o755)
    registry = tmp_path / "registry"
    registry.mkdir()
    if already:
        (registry / "published").touch()
    (tmp_path / "package.json").write_text(json.dumps({"version": "0.1.0"}))
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "REGISTRY": str(registry),
            "PUBLISH": publish,
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (result.returncode == 0) is succeeds, result.stderr
    assert (registry / "calls").exists() is publishes
