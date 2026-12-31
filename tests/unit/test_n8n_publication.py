"""The n8n publish job selects a stable package version from its tag and publishes it once."""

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


def test_the_publisher_uses_the_tarball_that_loaded_without_dev_dependencies() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/n8n-publish.yml").read_text())["jobs"]
    check = jobs["check"]["steps"]
    publish = jobs["publish"]["steps"]
    load = next(s for s in check if "tar -xzf" in s.get("run", ""))
    upload = next(s for s in check if s.get("uses", "").startswith("actions/upload-artifact@"))
    download = next(
        s for s in publish if s.get("uses", "").startswith("actions/download-artifact@")
    )
    assert check.index(load) < check.index(upload)
    assert upload["with"]["path"] == "integrations/n8n/package.tgz"
    assert upload["with"]["name"] == download["with"]["name"] == "n8n-package"
    assert not any("pnpm" in step.get("run", "") for step in publish)
    assert any("tar -xOzf package.tgz package/package.json" in s.get("run", "") for s in publish)


_FAKE_NPM = """#!/bin/sh
# view finds the version once it is in the fake registry and $LAG views of it
# have come back stale; publish acts by $PUBLISH.
case "$1" in
  view)
    test -e "$REGISTRY/published" || exit 1
    echo view >> "$REGISTRY/views"
    test "$(wc -l < "$REGISTRY/views")" -gt "$LAG" ;;
  publish)
    test "$*" = "publish ./package.tgz --provenance --access public" || exit 1
    echo publish >> "$REGISTRY/calls"
    case "$PUBLISH" in
      ok) touch "$REGISTRY/published" ;;
      race) touch "$REGISTRY/published"; exit 1 ;;
      *) exit 1 ;;
    esac ;;
esac
"""


@pytest.mark.parametrize(
    ("already", "publish", "lag", "succeeds", "publishes"),
    [
        (True, "ok", 0, True, False),
        (False, "ok", 0, True, True),
        (False, "race", 0, True, True),
        (False, "race", 4, True, True),
        (False, "race", 20, False, True),
        (False, "fail", 0, False, True),
    ],
    ids=[
        "already-published",
        "published",
        "lost-race",
        "lost-race-stale-registry",
        "lost-race-registry-never-shows-it",
        "refused",
    ],
)
def test_publication_stops_once_the_version_is_published(
    tmp_path: Path, already: bool, publish: str, lag: int, succeeds: bool, publishes: bool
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
    (bin_dir / "sleep").write_text("#!/bin/sh\n")
    (bin_dir / "sleep").chmod(0o755)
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
            "LAG": str(lag),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (result.returncode == 0) is succeeds, result.stderr
    assert (registry / "calls").exists() is publishes
