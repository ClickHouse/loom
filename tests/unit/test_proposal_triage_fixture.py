"""The labelled proposal set (`tests/fixtures/proposal_triage_set.json`) holds a case for
every code `memory.proposal_decide` documents. `tests/integration/test_proposal_triage_set.py`
decides the set against a server."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from server.memory.domain import proposal_triage as triage

ROOT = Path(__file__).resolve().parents[2]
SET: dict[str, Any] = json.loads(
    (ROOT / "tests" / "fixtures" / "proposal_triage_set.json").read_text("utf-8")
)
DOC = ROOT / "docs" / "features" / "memory" / "writing.md"


def _documented_codes() -> set[str]:
    """The `code` column of the table of results in the docs' proposals section."""
    lines = DOC.read_text("utf-8").splitlines()
    head = next(at for at, line in enumerate(lines) if line.startswith("| `code`"))
    codes: set[str] = set()
    for line in lines[head + 2 :]:
        if not line.startswith("|"):
            break
        cell = line.split("|")[1].strip().strip("`")
        codes.add("" if cell == '""' else cell)
    return codes


def test_every_code_of_the_table_has_a_case() -> None:
    """Fails when a code of the documented set has no case, when a case is labelled with
    a code the table does not hold, or when the table and the server's set differ."""
    documented = _documented_codes()
    assert documented == {"", triage.NOT_PROPOSED, triage.CHECKS_REQUIRED, *triage.REASONS}
    # A case with `http` labels a call refused whole, whose code is the error's.
    answered = [case for case in SET["cases"] if "http" not in case]
    labelled = {
        case[at] for case in answered for at in ("code", "replayed", "corrected") if at in case
    }
    assert sorted(documented - labelled) == []
    assert sorted(labelled - documented) == []
    assert all(case["http"] != 200 for case in SET["cases"] if "http" in case)
