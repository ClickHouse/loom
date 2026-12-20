"""ONNX Runtime's usage reporting is off in every Loom process: the `server` and
`loom_extractor` packages set the library's switch before it can load, so loading it
writes nothing under the home or the temporary directory."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SWITCH = "ORT_DISABLE_TELEMETRY"
_PACKAGES = ("server", "loom_extractor")


def _child(code: str, scratch: Path) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run `code` in a new interpreter under a home and a temporary directory of its
    own; the process, and what it left in the two. The interpreter gets no other
    variable of this process: the library also stays quiet where it sees a CI system's
    variable, and keeps its files elsewhere under a cache directory setting, and either
    would hide a missing switch."""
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
    pytest.importorskip("onnxruntime")
    done, left = _child(f"import {package}, onnxruntime", tmp_path)
    assert done.returncode == 0, done.stderr
    assert not left, f"the runtime left {left}"
