"""A fixture that borrows the store's eligibility seam gives it back as it found it: the
teardown restores what `use_eligibility` returned, not an empty seam that would leave the
next test without the wiring a server process has."""

from __future__ import annotations

import re
from pathlib import Path

from tests.unit.tracked_files import tracked

ROOT = Path(__file__).resolve().parents[2]
_CLEARED = re.compile(r"^\s*content_store\.use_eligibility\(None\)\s*$")


def test_no_fixture_clears_the_eligibility_seam_after_its_yield() -> None:
    hits: list[str] = []
    for rel in tracked("tests"):
        if not rel.endswith(".py"):
            continue
        lines = (ROOT / rel).read_text(encoding="utf-8").splitlines()
        after_yield = False
        for number, line in enumerate(lines, 1):
            if line.strip() == "yield" or line.strip().startswith("yield "):
                after_yield = True
            elif line.startswith(("def ", "async def ", "@")):
                after_yield = False
            elif after_yield and _CLEARED.match(line):
                hits.append(f"{rel}:{number}")
    assert not hits, hits
