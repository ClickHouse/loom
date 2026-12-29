"""The lite workflow is valid YAML with each key once and publishes nothing itself: the
release workflow calls it and publishes both wheels of a final release once the release
is out. The integration suite on Lite runs on a manual dispatch."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"


class _UniqueKeys(yaml.SafeLoader):
    """A loader that refuses a key repeated in one mapping, as GitHub does."""


def _mapping(loader: _UniqueKeys, node: yaml.MappingNode) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None, None, f"{key!r} is already defined", key_node.start_mark
            )
        seen.add(key)
    return loader.construct_mapping(node)


_UniqueKeys.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _workflow(name: str) -> dict[Any, Any]:
    return dict(yaml.load((WORKFLOWS / name).read_text(), Loader=_UniqueKeys))


def _jobs(name: str = "lite.yml") -> dict[str, Any]:
    return dict(_workflow(name)["jobs"])


def test_lite_publishes_nothing_on_its_own_events() -> None:
    # A push to main or a stray tag never uploads: PyPI takes a version once.
    lite = _workflow("lite.yml")
    assert not any("id-token" in (job.get("permissions") or {}) for job in lite["jobs"].values())
    # PyYAML reads the `on` key as True.
    assert "tags" not in lite[True]["push"] and "workflow_call" in lite[True]


def test_smoke_installs_both_built_wheels_even_on_an_older_release_line() -> None:
    (install,) = [
        step["run"] for step in _jobs()["smoke"]["steps"] if "uv pip install" in step.get("run", "")
    ]
    assert "dist/clickhouse_loom_lite-*.whl" in install
    assert "dist/clickhouse_loom_server-*.whl" in install
    assert "--only-binary :all:" in install
    assert '"${engine[@]}"' in install


def test_windows_service_installs_only_hashed_wheels() -> None:
    (install,) = [
        line.split()
        for step in _jobs()["windows-service"]["steps"]
        for line in step.get("run", "").splitlines()
        if "pip install" in line
    ]
    assert {"--user", "--require-hashes", "--only-binary=:all:", "--no-deps"} <= set(install)
    assert install[install.index("-r") + 1] == "dist/windows-service.txt"


def test_a_final_release_publishes_both_wheels_after_the_release_is_out() -> None:
    jobs = _jobs("release.yml")
    assert jobs["lite"]["uses"] == "./.github/workflows/lite.yml"
    assert jobs["lite"]["with"] == {
        "release": True,
        "final": "${{ !inputs.dry_run && needs.version.outputs.prerelease != 'true' }}",
        "dry_run": "${{ inputs.dry_run == true }}",
    }
    server = jobs["pypi-server"]
    assert server["needs"] == ["version", "release-check", "lite"]
    for condition in (
        "needs.release-check.result == 'success'",
        "needs.lite.result == 'success'",
        "needs.version.outputs.prerelease != 'true'",
    ):
        assert condition in server["if"]
    assert "pypi-server" in jobs["pypi-lite"]["needs"]
    assert "needs.pypi-server.result == 'success'" in jobs["pypi-lite"]["if"]


@pytest.mark.parametrize(
    ("job", "project", "environment"),
    [
        ("pypi-server", "server", "pypi-lite"),
        ("pypi-lite", "lite", "pypi-lite-package"),
    ],
)
def test_each_pending_publisher_gets_only_its_own_tested_wheel(
    tmp_path: Path, job: str, project: str, environment: str
) -> None:
    publish = _jobs("release.yml")[job]
    assert publish["environment"]["name"] == environment
    assert publish["permissions"] == {"id-token": "write"}
    download, select, upload = publish["steps"]
    assert download["with"]["name"] == "lite-dist"
    assert upload["uses"].startswith("pypa/gh-action-pypi-publish@")
    assert upload["with"]["skip-existing"] is True
    assert select["env"]["VERSION"] == "${{ needs.version.outputs.version }}"
    dist = tmp_path / download["with"]["path"]
    dist.mkdir()
    for filename in ("lite-requirements.txt", "windows-service.txt", "other.whl"):
        (dist / filename).touch()
    for name in ("server", "lite"):
        (dist / f"clickhouse_loom_{name}-1.5.0-py3-none-any.whl").write_text(name)
    subprocess.run(
        ["bash", "-eu", "-c", select["run"]],
        cwd=tmp_path,
        env={**os.environ, "VERSION": "1.5.0"},
        check=True,
    )
    (wheel,) = (tmp_path / upload["with"]["packages-dir"]).iterdir()
    assert wheel.name == f"clickhouse_loom_{project}-1.5.0-py3-none-any.whl"
    assert wheel.read_text() == project


def test_missing_lite_wheel_stops_the_server_upload(tmp_path: Path) -> None:
    download, select, _ = _jobs("release.yml")["pypi-server"]["steps"]
    dist = tmp_path / download["with"]["path"]
    dist.mkdir()
    (dist / "clickhouse_loom_server-1.5.0-py3-none-any.whl").touch()
    result = subprocess.run(
        ["bash", "-eu", "-c", select["run"]],
        cwd=tmp_path,
        env={**os.environ, "VERSION": "1.5.0"},
    )
    assert result.returncode != 0


def test_npm_publishes_the_smoked_launcher_after_its_python_package() -> None:
    lite = _jobs()
    publish = _jobs("release.yml")["npm-lite"]
    assert publish["environment"]["name"] == "npm"
    assert "pypi-lite" in publish["needs"]
    assert "needs.pypi-lite.result == 'success'" in publish["if"]
    for job, action in [
        (lite["build"], "upload"),
        (lite["smoke"], "download"),
        (publish, "download"),
    ]:
        assert any(
            step.get("uses", "").startswith(f"actions/{action}-artifact@")
            and step["with"]["name"] == "lite-npm"
            for step in job["steps"]
        )


def test_the_integration_suite_on_lite_runs_on_a_manual_dispatch_alone() -> None:
    integration = _jobs()["integration"]
    # Not when release.yml calls it from a dispatched dry run.
    assert integration["if"] == (
        "${{ github.event_name == 'workflow_dispatch' && !inputs.release }}"
    )
    assert "permissions" not in integration and "environment" not in integration
    assert [step.get("run") for step in integration["steps"]][-1] == "make test-integration-lite"


@pytest.mark.parametrize(
    "engine", ["chdb-core>=26.12.0", "chdb-core!=26.12.1,>=26.12.0", "chdb-core<26.13,>=26.12.0"]
)
def test_the_scan_names_the_engine_at_the_release_an_install_takes(
    tmp_path: Path, engine: str
) -> None:
    """Trivy reads only a requirements file's exact pins, and Lite asks for the engine at
    or above its floor. The scan names the engine at the release uv resolves for its
    specifiers and keeps every other line, a package whose name starts with the engine's
    among them. The wheel's metadata sorts the specifiers, so an excluded release comes
    before the floor. Fails when the step copies the floor as it stands, which leaves the
    engine out of the CVE gate and the SBOM, finds the engine by its floor, which fails the
    workflow when a release is excluded, or by a prefix of its name."""
    steps = _jobs()["scan"]["steps"]
    named = [s.get("name") for s in steps]
    at = named.index("Name the pinned set as a requirements file")
    assert any("setup-uv" in s.get("uses", "") for s in steps[:at])
    assert steps[at]["shell"] == "bash"
    (tmp_path / "dist").mkdir()
    lines = ["chdb-core-stubs==1.0", engine, "chdb==3.0.0", "httpx==0.28.1"]
    (tmp_path / "dist/lite-requirements.txt").write_text("\n".join(lines) + "\n")
    (tmp_path / "bin").mkdir()
    uv = tmp_path / "bin/uv"
    # The whole of what the step pipes in, so a second line it sends fails the match too.
    uv.write_text(
        f'#!/bin/sh\nasked=$(cat)\n[ "$asked" = "{engine}" ] && echo chdb-core==26.12.3\n'
    )
    uv.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", steps[at]["run"]],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
    )
    written = (tmp_path / "scan/requirements.txt").read_text().splitlines()
    assert written == ["chdb-core-stubs==1.0", "chdb==3.0.0", "httpx==0.28.1", "chdb-core==26.12.3"]
