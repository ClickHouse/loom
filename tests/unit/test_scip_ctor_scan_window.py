"""A full C++ run claims `ctor_calls` only when its constructor scan read every document
of the index. The harness passes `--changed-files` with `--full`, so a document the scan
cannot read can sit outside the files the delta lists; nothing is then listed as skipped,
and the claim must still be withheld (the scan-completeness check is the converter's,
`_Run.ctors_complete`)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from tests.unit.test_scip_to_delta_cli import _CONVERTER
from tests.unit.test_scip_to_delta_skip import _overload_index


def _features(tmp_path: Path, *, bad: bool) -> tuple[list[str], dict]:
    """The `--full` run over src/ok.cpp only, as the harness invokes the converter."""
    index, root = _overload_index(tmp_path, bad=bad)
    window = tmp_path / "changed.txt"
    window.write_text("src/ok.cpp\n")
    out = tmp_path / ("bad.json" if bad else "good.json")
    cmd = [sys.executable, str(_CONVERTER), "--index", str(index), "--commit", "h" * 40]
    cmd += ["--source-root", str(root), "--full", "--changed-files", str(window)]
    cmd += ["--dry-run", str(out)]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    delta = json.loads(out.read_text())
    return delta.get("features", []), delta


def test_an_undecodable_header_outside_the_window_withholds_the_ctor_claim(
    tmp_path: Path,
) -> None:
    """src/foo.h, which holds Foo's constructor, fails to decode and the window holds
    only src/ok.cpp: the delta lists no skipped file, yet the scan behind the claim
    missed a document, so there is no `ctor_calls`."""
    features, delta = _features(tmp_path, bad=True)
    assert [f["path"] for f in delta["files"]] == ["src/ok.cpp"]
    assert delta["skipped_files"] == []
    assert features == []


def test_the_same_window_over_a_whole_index_claims_ctor_calls(tmp_path: Path) -> None:
    features, _ = _features(tmp_path, bad=False)
    assert features == ["ctor_calls"]
