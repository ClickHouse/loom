"""ONNX Runtime's usage reporting is off in every Loom process on Linux and macOS: the
`server` package and the extractor's `loom_extractor.stt` package set the library's
switch as they are imported, every file that loads the library has the switch set by
then, and loading it after either package writes nothing under the home or the
temporary directory. The library's Windows build has no such reporter."""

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
# Calls that load a module by its name.
_BY_NAME = {"importorskip", "import_module", "__import__"}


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


def _lines(tree: ast.Module) -> tuple[list[int], list[int]]:
    """The lines of `tree` that load a library, by an import statement or by a literal
    name, and the lines that set the switch: an import of a package that sets it, or
    the assignment itself."""
    loads, sets = [], []
    for node in ast.walk(tree):
        modules: list[str] = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            module = node.module or ""
            modules = [module, *(f"{module}.{alias.name}" for alias in node.names)]
        elif isinstance(node, ast.Call):
            func, first = node.func, node.args[0] if node.args else None
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if called in _BY_NAME and isinstance(first, ast.Constant):
                modules = [str(first.value)]
        elif isinstance(node, ast.Assign):
            keys = [t.slice for t in node.targets if isinstance(t, ast.Subscript)]
            if any(isinstance(key, ast.Constant) and key.value == _SWITCH for key in keys):
                sets.append(node.lineno)
        if any(module.split(".")[0] in _LIBRARIES for module in modules):
            loads.append(node.lineno)
        if any(m == p or m.startswith(f"{p}.") for m in modules for p in _PACKAGES):
            sets.append(node.lineno)
    return sorted(loads), sorted(sets)


def _loaders() -> dict[str, bool]:
    """Each tracked Python file that loads a library, and whether the switch is set by
    then: the file is in a package that sets it, or sets it above its first load. No
    file in a dot directory: a source archive has no list of what git tracks, and a
    virtualenv made in it holds the libraries themselves."""
    found = {}
    covered = tuple(_PACKAGES.values())
    for name in tracked():
        hidden = any(part.startswith(".") for part in Path(name).parts)
        if not name.endswith(".py") or hidden or not (_REPO / name).is_file():
            continue
        text = (_REPO / name).read_text(encoding="utf-8", errors="replace")
        if not any(library in text for library in _LIBRARIES):
            continue
        loads, sets = _lines(ast.parse(text))
        if loads:
            found[name] = name.startswith(covered) or (bool(sets) and sets[0] < loads[0])
    return found


def test_every_file_that_loads_the_runtime_has_the_switch_set_by_then() -> None:
    """A loader anywhere else can run before either package is imported."""
    loaders = _loaders()
    stray = sorted(name for name, covered in loaders.items() if not covered)
    assert not stray, f"{stray} load the runtime before {_SWITCH} is set"
    # The scan sees each kind of loader there is: one in each package, a script that
    # sets the switch itself, and a load by name below an import of `server`.
    assert {
        "server/embedding/local.py",
        "extractor/loom_extractor/stt/vad.py",
        "tests/fixtures/media/make_clips.py",
        "tests/unit/test_local_models.py",
    } <= set(loaders)


def test_the_scan_sees_each_spelling() -> None:
    source = """import os
import onnxruntime as ort
from fastembed.text import TextEmbedding
pytest.importorskip("onnx_asr")
importlib.import_module("sherpa_onnx.audio")
from server.embedding import local
from loom_extractor import stt
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
import loom_extractor
from . import onnxruntime
"""
    assert _lines(ast.parse(source)) == ([2, 3, 4, 5], [6, 7, 8])
