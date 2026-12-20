"""ONNX Runtime's usage reporting is off in every Loom process: the `server` package and
the extractor's `loom_extractor.stt` package set the library's switch as they are
imported, every module that loads the library is inside one of the two, and loading it
after either writes nothing under the home or the temporary directory."""

from __future__ import annotations

import ast
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.unit.tracked_files import tracked

_REPO = Path(__file__).resolve().parents[2]
_SWITCH = "ORT_DISABLE_TELEMETRY"
# Each package that sets the switch, and the directory of the modules it covers.
_PACKAGES = {"server": "server/", "loom_extractor.stt": "extractor/loom_extractor/stt/"}
# The library, and the packages that load it as they are imported.
_LIBRARIES = {"onnxruntime", "fastembed", "onnx_asr", "sherpa_onnx"}
# Run by hand to make the media fixtures. It loads the diarizer's own bundled runtime,
# an earlier release that has no reporter.
_BY_HAND = {"tests/fixtures/media/make_clips.py"}


def _child(code: str, scratch: Path) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run `code` in a new interpreter under a home and a temporary directory of its
    own; the process, and what it left in the two. Of this process's variables the
    interpreter gets `PATH` alone: the library also stays quiet where it sees a CI
    system's variable, and keeps its files elsewhere under a cache directory setting,
    and either would hide a missing switch."""
    home, tmp = scratch / "home", scratch / "tmp"
    home.mkdir()
    tmp.mkdir()
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "PYTHONPATH": os.pathsep.join([str(_REPO), str(_REPO / "extractor")]),
        **dict.fromkeys(("HOME", "USERPROFILE"), str(home)),
        **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(tmp)),
    }
    if sys.platform == "win32":
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]  # Python does not start without it
    done = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    left = sorted(str(p.relative_to(scratch)) for d in (home, tmp) for p in d.rglob("*"))
    return done, left


@pytest.mark.parametrize("package", _PACKAGES)
def test_importing_the_package_sets_the_runtimes_switch(package: str, tmp_path: Path) -> None:
    done, _ = _child(f"import os, {package}; print(os.environ.get('{_SWITCH}'))", tmp_path)
    assert (done.returncode, done.stdout.strip()) == (0, "1"), done.stderr


@pytest.mark.parametrize("package", _PACKAGES)
def test_the_runtime_loaded_after_the_package_leaves_no_file(package: str, tmp_path: Path) -> None:
    if importlib.util.find_spec("onnxruntime") is None:
        pytest.skip("onnxruntime is not installed: uv sync --extra dev brings it")
    done, left = _child(f"import {package}, onnxruntime", tmp_path)
    assert done.returncode == 0, done.stderr
    assert not left, f"the runtime left {left}"


def _loaders() -> set[str]:
    """The tracked Python files with an import statement for one of the libraries."""
    found = set()
    for name in tracked("*.py"):
        path = _REPO / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if not any(library in text for library in _LIBRARIES):
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:  # a fixture that is not Python: nothing can import it
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                modules = [node.module or ""]
            else:
                continue
            if any(module.split(".")[0] in _LIBRARIES for module in modules):
                found.add(name)
    return found


def test_only_a_module_under_a_package_that_sets_the_switch_loads_the_runtime() -> None:
    """A loader anywhere else can run before either package is imported."""
    loaders = _loaders()
    covered = tuple(_PACKAGES.values())
    stray = sorted(name for name in loaders - _BY_HAND if not name.startswith(covered))
    assert not stray, f"{stray} load the runtime outside {covered}"
    # The scan sees the loaders there are, and the exception is still one.
    assert {"server/embedding/local.py", "extractor/loom_extractor/stt/vad.py"} <= loaders
    assert _BY_HAND <= loaders
