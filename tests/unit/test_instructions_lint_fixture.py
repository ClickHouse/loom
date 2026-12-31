"""The browser port's fixture is whatever the Python instruction check returns."""

from __future__ import annotations

import sys
from pathlib import Path

from tests._inner_run import run_inner

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "docs_site" / "instructions_lint_fixture.py"


def test_instruction_lint_fixture_matches_python() -> None:
    completed = run_inner([sys.executable, str(SCRIPT), "--check"], cwd=ROOT)
    assert completed.returncode == 0, completed.stderr or completed.stdout
