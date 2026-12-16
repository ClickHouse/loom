"""The committed long-task rows reproduce the published verdicts, and the sealed texts are intact."""

import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "bench" / "issue_fix_long"


def _read(*args: str) -> str:
    cmd = [sys.executable, str(BENCH / "read.py"), *args]
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout


def test_reader_selftest() -> None:
    _read("--selftest")


def test_rows_reproduce_the_published_verdicts() -> None:
    out = _read(str(ROOT / "bench/results/issue_fix_long_sessions.tsv"), str(BENCH / "tasks.json"))
    for line in (
        "dollars per resolved issue +10.9% [-20.7, +55.9]; seconds per resolved issue -6.5% [-27.8, +24.7]",
        "THE DECISION RULE, the older group: dollars per resolved issue: NOT SHOWN; "
        "seconds per resolved issue: NOT SHOWN",
        "dollars a session -6.9% [-18.3, +5.5]; seconds a session -18.1% [-28.8, -4.0]",
        "THE DECISION RULE, the newer group: seconds a session: SHOWN; dollars a session: LEVEL",
    ):
        assert line in out, line


def test_sealed_texts_are_byte_for_byte() -> None:
    full = hashlib.sha256((BENCH / "preregistration-full.txt").read_bytes()).hexdigest()
    assert (BENCH / "preregistration.txt").read_text().rstrip().endswith(full)
