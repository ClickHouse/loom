"""Loom Lite's pinned dependencies (lite/hatch_build.py): the lock's pins for the
server's extras, and an extra with wheels on some platforms only, under its marker.
The hook imports hatchling, which the test environment does not install, so a stub
stands in for its base class. The server's Pillow, which the lock builds from source
for the local-embedder extra, is here too: its pin, the chat app's build of the same
archive, and the headers a workflow job installs before it installs that extra. So is
the locked clickhouse-connect: its chDB client defines and calls the summaries Lite
replaces, and reaches them through `ChdbClient._backend`."""

from __future__ import annotations

import ast
import importlib.metadata
import importlib.util
import re
import sys
import tomllib
import types
from pathlib import Path
from typing import Any

import pytest
import yaml

from server.core import paths
from tests.unit.workflow_expressions import expression_value

LITE = paths.REPO_ROOT / "lite"


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch) -> Any:
    interface = types.ModuleType("hatchling.metadata.plugin.interface")
    interface.MetadataHookInterface = object  # type: ignore[attr-defined]
    for name in ("hatchling", "hatchling.metadata", "hatchling.metadata.plugin"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, interface.__name__, interface)
    spec = importlib.util.spec_from_file_location("lite_hatch_build", LITE / "hatch_build.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_platform_extra_adds_its_pins_under_its_marker(
    hook: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = {
        ("aws",): ["boto3==1.44.13", "tzdata==2026.4 ; sys_platform == 'win32'"],
        ("aws", "lemma"): [
            "boto3==1.44.13",
            "lemmagen3==3.5.2",
            "pybind11==3.1.0 ; python_full_version < '3.14'",
            "tzdata==2026.4 ; sys_platform == 'win32'",
        ],
    }
    monkeypatch.setattr(hook, "locked", lambda root, extras: lock[tuple(extras)])
    marker = "sys_platform == 'darwin'"
    assert hook.pinned(Path("."), ["aws"], {"lemma": marker}) == [
        "boto3==1.44.13",
        "tzdata==2026.4 ; sys_platform == 'win32'",
        "lemmagen3==3.5.2 ; sys_platform == 'darwin'",
        "pybind11==3.1.0 ; (python_full_version < '3.14') and (sys_platform == 'darwin')",
    ]


def test_pillow_source_is_scoped_to_the_local_embedder() -> None:
    """A project-wide constraint also forces wheel-only Lite and SDK installs to build Pillow."""
    from packaging.requirements import Requirement

    project = tomllib.loads((paths.REPO_ROOT / "pyproject.toml").read_text())
    uv = project["tool"]["uv"]
    constraints = uv.get("constraint-dependencies", [])
    assert all(Requirement(req).name.lower() != "pillow" for req in constraints)
    source = uv["sources"]["pillow"]
    assert source["extra"] == "local-embedder"
    lock = tomllib.loads((paths.REPO_ROOT / "uv.lock").read_text())
    (pillow,) = [pkg for pkg in lock["package"] if pkg["name"] == "pillow"]
    assert pillow["source"]["url"] == source["url"]
    renderer = paths.REPO_ROOT / "dev/pipecat_demo/renderer-requirements.txt"
    assert (
        f"Pillow @ {source['url']} --hash={pillow['sdist']['hash']}"
        in renderer.read_text().splitlines()
    )


def test_the_chat_app_builds_the_server_s_pillow_archive() -> None:
    """The chat app draws its charts with Pillow: its lock builds the archive the server's
    lock verifies, at the same hash."""

    def locked(root: Path) -> tuple[str, str]:
        lock = tomllib.loads((root / "uv.lock").read_text())
        (pillow,) = [pkg for pkg in lock["package"] if pkg["name"] == "pillow"]
        return pillow["source"]["url"], pillow["sdist"]["hash"]

    app = tomllib.loads((paths.REPO_ROOT / "chat_app/pyproject.toml").read_text())
    url, digest = locked(paths.REPO_ROOT)
    assert app["tool"]["uv"]["sources"]["pillow"] == {"url": url}
    assert locked(paths.REPO_ROOT / "chat_app") == (url, digest)


def _runs(job: dict[str, Any]) -> list[str]:
    return [str(s.get("run", "")) for s in job.get("steps", [])]


def test_a_job_that_installs_the_local_embedder_installs_pillows_headers_first() -> None:
    """The lock builds Pillow from source for this extra: on a runner without the JPEG and
    zlib headers the install fails before a test runs."""
    # The Debian packages the build compiles against (docs/development/local-development.md).
    headers = {"libjpeg-dev", "zlib1g-dev"}
    # The extra by name, with every extra, and in a requirement's brackets.
    extra = re.compile(
        r"--extra[ =]local-embedder|--all-extras|[\w.]\[[\w, -]*local-embedder[\w, -]*\]"
    )
    installing, unprepared = [], []
    for workflow in sorted((paths.REPO_ROOT / ".github/workflows").glob("*.yml")):
        for name, job in yaml.safe_load(workflow.read_text())["jobs"].items():
            script = "\n".join(_runs(job))
            install = extra.search(script)
            if install is None:
                continue
            installing.append(f"{workflow.name}: {name}")
            # What the job runs before the install of the extra, in the same step too.
            before = script[: install.start()]
            if "apt-get install" not in before or not headers <= set(before.split()):
                unprepared.append(f"{workflow.name}: {name}")
    assert installing, "no job is read: add the spelling a job installs the extra with"
    assert unprepared == []


def test_the_locked_chdb_driver_has_the_summaries_lite_replaces() -> None:
    """Fails when uv.lock moves clickhouse-connect to a release whose chDB client lacks a
    summary `chdb._count_rows_written` replaces, or the `_backend` it reaches them through,
    which would refuse every Lite start, or no longer calls one, which would bring back 0
    written rows, or when the refusal still names the old release. The driver's modules are
    read, not imported: they import chDB, which the unit job does not install."""
    from server.core import chdb

    lock = tomllib.loads((paths.REPO_ROOT / "uv.lock").read_text())
    (driver,) = [pkg for pkg in lock["package"] if pkg["name"] == "clickhouse-connect"]
    assert chdb.LOCKED_CLICKHOUSE_CONNECT == driver["version"]
    assert importlib.metadata.version("clickhouse-connect") == driver["version"]
    spec = importlib.util.find_spec("clickhouse_connect")
    assert spec is not None and spec.origin is not None
    module = Path(spec.origin).parent / "driver" / "_backend" / "chdb_backend.py"
    (backend,) = [
        node
        for node in ast.parse(module.read_text()).body
        if isinstance(node, ast.ClassDef) and node.name == "ChdbBackend"
    ]
    defined = {node.name for node in backend.body if isinstance(node, ast.FunctionDef)}
    called = {
        node.func.attr
        for node in ast.walk(backend)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "self"
    }
    assert set(chdb._DRIVER_SUMMARIES) <= defined & called
    (facade,) = [
        node
        for node in ast.parse((module.parent.parent / "_chdbclient.py").read_text()).body
        if isinstance(node, ast.ClassDef) and node.name == "ChdbClient"
    ]
    assert any(
        isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and (target.value.id, target.attr) == ("self", "_backend")
            for target in node.targets
        )
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "ChdbBackend"
        for node in ast.walk(facade)
    )


def test_lite_takes_the_newest_engine_from_the_release_the_preflight_names() -> None:
    from packaging.requirements import Requirement

    from server.core import chdb

    config = tomllib.loads((LITE / "pyproject.toml").read_text())["tool"]["hatch"]["metadata"]
    engine = [r for r in config["hooks"]["custom"]["requires"] if r.startswith("chdb-core")]
    assert len(engine) == 1
    # A floor, never a pin: every install of Lite resolves the newest chdb-core on PyPI. A
    # release that breaks Loom may be left out with `!=`, or a line of them with `<`
    # (docs/architecture/loom-lite.md). The workflows read the floor from the text with
    # sed (ci.yml, lite.yml), so it comes first.
    assert re.match(rf"chdb-core>={re.escape(chdb.MIN_CHDB_CORE)}(,|$)", engine[0])
    specs = Requirement(engine[0]).specifier
    assert {s.operator for s in specs} <= {">=", "!=", "<"}
    assert [s.version for s in specs if s.operator == ">="] == [chdb.MIN_CHDB_CORE]


def test_lite_checks_the_pillow_release_it_pins_before_publication(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    import urllib.error

    from scripts.gates import lite_pillow

    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    pin = lite_pillow.pinned()
    lock = tomllib.loads((paths.REPO_ROOT / "uv.lock").read_text())
    (pillow,) = [pkg for pkg in lock["package"] if pkg["name"] == "pillow"]
    assert pin == pillow["version"].removesuffix(".dev0")
    asked = []
    monkeypatch.setattr(lite_pillow, "published", lambda version: asked.append(version) or False)
    # A final requires Lite. Candidates and rehearsals can build without the wheel.
    assert lite_pillow.main([""]) == 0
    assert capsys.readouterr().out.startswith(f"::warning title=pillow {pin} is not on PyPI::")
    assert lite_pillow.main(["--release"]) == 0
    capsys.readouterr()
    assert lite_pillow.main(["--final"]) == 1
    assert capsys.readouterr().out.startswith(f"::error title=pillow {pin} is not on PyPI::")
    assert asked == [pin, pin, pin]
    monkeypatch.setattr(lite_pillow, "published", lambda version: True)
    assert lite_pillow.main(["--release"]) == 0
    assert lite_pillow.main(["--final"]) == 0
    assert output.read_text().split() == ["published=false"] * 3 + ["published=true"] * 2

    def outage(version: str) -> bool:
        raise urllib.error.URLError("temporary failure in name resolution")

    # A PyPI outage warns and fails a release: it proves nothing, and a release run that
    # ended green would hold its SDK.
    monkeypatch.setattr(lite_pillow, "published", outage)
    capsys.readouterr()
    assert lite_pillow.main([""]) == 0
    assert capsys.readouterr().out.startswith("::warning title=PyPI did not answer::")
    assert lite_pillow.main(["--release"]) == 1
    assert capsys.readouterr().out.startswith("::error title=PyPI did not answer::")
    assert lite_pillow.main(["--final"]) == 1
    assert output.read_text().split()[-3:] == ["published=unknown"] * 3


def test_the_lite_workflow_waits_on_pillow_and_runs_for_all_the_wheel_ships() -> None:
    import ast
    from fnmatch import fnmatch

    workflow = yaml.safe_load((paths.REPO_ROOT / ".github/workflows/lite.yml").read_text())
    jobs = workflow["jobs"]
    # One line when the Pillow release Lite pins is not on PyPI, not one install failure
    # per cell, and then no smoke. The engine is a floor on PyPI, so nothing waits for a
    # release of it, and the integration job installs from the lock.
    (pillow,) = [s for s in jobs["cells"]["steps"] if s.get("id") == "pillow"]
    assert pillow["run"] == 'python3 scripts/gates/lite_pillow.py "$MODE"'

    # Check again before the smoke tests, even after a successful preflight.
    def mode(event: str, **inputs: bool) -> object:
        known = {"github.event_name": event, **{f"inputs.{k}": v for k, v in inputs.items()}}
        # An input the run does not set reads as null, as on GitHub.
        context = {"N": None, "C": lambda name: known.get(name)}
        return expression_value(pillow["env"]["MODE"], context)

    for event in ("pull_request", "push", "schedule", "workflow_dispatch"):
        assert mode(event) == "", event
    # release.yml calls lite.yml from its tag push and from its manual dispatch.
    for event in ("push", "workflow_dispatch"):
        for dry_run in (True, False):
            assert mode(event, release=True, dry_run=dry_run) == "--release", (event, dry_run)
        assert mode(event, release=True, final=True) == "--final"
    assert jobs["cells"]["outputs"]["published"] == "${{ steps.pillow.outputs.published }}"
    assert jobs["smoke"]["needs"] == ["cells", "build"]
    assert jobs["smoke"]["if"] == "${{ needs.cells.outputs.published == 'true' }}"
    assert "needs" not in jobs["integration"]
    cells = next(s["run"] for s in jobs["cells"]["steps"] if s.get("id") == "cells")
    assert '"windows-latest"' in cells
    selector = cells.split("lite='", 1)[1].split("'", 1)[0]
    for path in (
        "server/cli/_lite_child.py",
        "server/cli/lite_service.py",
        "server/cli/_lite_windows.py",
        "server/cli/serve.py",
        "server/cli/local_llm_preset.py",
        "server/core/file_lock.py",
    ):
        assert re.search(selector, path), path
    assert jobs["smoke"]["defaults"]["run"]["shell"] == "bash"
    smoke, pair = [s for s in jobs["smoke"]["steps"] if "lite_smoke.py" in s.get("run", "")]
    assert smoke["working-directory"] == pair["working-directory"] == "${{ runner.temp }}"
    # Every check holds the release on every cell; the pair's one known Windows exit is a
    # warning of the script's own (`lite_smoke.WINDOWS_BOOT_EXIT`), not of the step.
    assert "continue-on-error" not in smoke and "continue-on-error" not in pair
    assert pair["run"].rstrip().endswith("--pair")
    triggers = workflow[True]  # YAML reads the key `on` as True
    pr = triggers["pull_request"]["paths"]
    # Everything the server wheel ships (hatch_build.py), and the SDK the smoke drives.
    tree = ast.parse((paths.REPO_ROOT / "hatch_build.py").read_text())
    (shipped,) = [
        ast.literal_eval(n.value)
        for n in tree.body
        if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "SHIPPED"
    ]
    for path in [*shipped, "server/x.py", "extractor/x.py", "docs/x.md", "sdk/python/loom/x.py"]:
        probe = f"{path}/x" if not Path(path).suffix else path
        assert any(fnmatch(probe, pattern) for pattern in pr), path
    assert triggers["push"]["branches"] == ["main"] and triggers["schedule"]


def test_a_final_requires_lite_before_it_publishes_images_or_packages() -> None:
    jobs = yaml.safe_load((paths.REPO_ROOT / ".github/workflows/release.yml").read_text())["jobs"]
    (check,) = [s for s in jobs["preflight"]["steps"] if "lite_pillow.py" in s.get("run", "")]
    assert check["run"] == 'python3 scripts/gates/lite_pillow.py "$MODE"'
    for dry_run in (True, False):
        for rc in ("true", "false"):
            values = {"inputs.dry_run": dry_run, "needs.version.outputs.prerelease": rc}
            context = {
                "N": lambda job, name, data=values: data[f"needs.{job}.{name}"],
                "C": values.get,
            }
            final = not dry_run and rc == "false"
            assert expression_value(jobs["lite"]["with"]["final"], context) is final
            assert expression_value(check["env"]["MODE"], context) == ("--final" if final else "")
    assert "needs.pypi-lite.result == 'success'" in jobs["pypi"]["if"]
    assert "needs.pypi-lite.result == 'success'" in jobs["npm-lite"]["if"]

    def needs(job: dict) -> list[str]:
        value = job.get("needs", [])
        return [value] if isinstance(value, str) else list(value)

    waiting = {
        name for name, job in jobs.items() if {"lite", "pypi-server", "pypi-lite"} & set(needs(job))
    }
    assert waiting == {
        "docker-tag",
        "github-release",
        "pypi-server",
        "pypi-lite",
        "npm-lite",
        "pypi",
    }


@pytest.mark.parametrize("minor", [12, 13])
def test_lite_has_a_locked_re2_wheel_for_macos_14_on_apple_silicon(minor: int) -> None:
    from packaging.tags import cpython_tags, mac_platforms
    from packaging.utils import parse_wheel_filename

    lock = tomllib.loads((paths.REPO_ROOT / "uv.lock").read_text())
    (re2,) = [pkg for pkg in lock["package"] if pkg["name"] == "google-re2"]
    platforms = list(mac_platforms((14, 0), "arm64"))
    supported = set(cpython_tags((3, minor), abis=[f"cp3{minor}"], platforms=platforms))
    assert any(
        supported.intersection(parse_wheel_filename(Path(wheel["url"]).name)[3])
        for wheel in re2["wheels"]
    ), re2["version"]


def test_lite_runs_the_images_extras_and_lemma_where_it_has_wheels() -> None:
    config = tomllib.loads((LITE / "pyproject.toml").read_text())["tool"]["hatch"]["metadata"]
    hooks = config["hooks"]["custom"]
    server = next(r for r in hooks["requires"] if r.startswith("clickhouse-loom-server["))
    assert set(server.split("[")[1].split("]")[0].split(",")) == {
        "extractor",
        "local-embedder",
        "code",
        "aws",
    }
    # lemmagen3 publishes no Linux arm64 wheel, and Lite installs from wheels alone.
    assert hooks["platform_extras"] == {
        "lemma": "sys_platform == 'darwin' or (sys_platform == 'linux' and platform_machine == 'x86_64')"
    }
