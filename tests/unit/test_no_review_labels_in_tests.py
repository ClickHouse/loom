"""A test names the behaviour it pins, not the finding or review round that asked for it:
the ledger labels of a review (a section banner such as `L2a:`, a round-qualified id such as
`R2A-1`, a finding id such as `GM3-5`) and "the scenario of the review" are not public copy (AGENTS.md, public-copy rules)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.unit.tracked_files import tracked

ROOT = Path(__file__).resolve().parents[2]
_LABELS = (
    re.compile(r"#\s*-{2,}\s+L\d+[a-z]?:"),
    re.compile(r"\bR\d[A-Z]-[A-Z]?\d+\b"),
    re.compile(r"scenario of the r[e]view", re.I),
    # the ids of a review's findings: a reviewer's prefix, a round, a priority
    re.compile(r"\b(?:GM|CX|LF|LK)\d*-\d+\b"),
    re.compile(r"\bP[0-3]-\d+\b"),
)


def _labelled(line: str) -> bool:
    return any(label.search(line) for label in _LABELS)


@pytest.mark.parametrize("label", ["R2A-1", "R2A-K1", "R4B-12", "GM3-5", "L2a banner"])
def test_the_scanner_catches_a_numbered_and_a_lettered_round_id(label: str) -> None:
    line = "# ---- L2a: setup" if label == "L2a banner" else f"# see {label}"
    assert _labelled(line)


def test_no_test_carries_a_review_label() -> None:
    hits: list[str] = []
    for rel in tracked("tests"):
        if not rel.endswith(".py") or rel.endswith("test_no_review_labels_in_tests.py"):
            continue
        for number, line in enumerate((ROOT / rel).read_text(encoding="utf-8").splitlines(), 1):
            if _labelled(line):
                hits.append(f"{rel}:{number}: {line.strip()[:80]}")
    assert not hits, hits
