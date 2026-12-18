"""Every reference rule finishes a 1 MiB adversarial input within 100 ms of CPU time,
so a test running beside it does not count: the shipped rules, every profile sample's
rules and backtracking-prone patterns, over the inputs of
tests/fixtures/links/adversarial_re2.py. RE2 is linear in the input for any program;
the program bound, the match bound and the scan budget keep the constant small."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from server.knowledge.domain import reference_rules as rr
from tests.fixtures.links import adversarial_re2

SAMPLES = Path(__file__).resolve().parents[1] / "fixtures" / "links" / "profile_samples"
BOUND_S = 0.1
CONTEXT = rr.MatchContext(container={"owner": "acme", "repo": "widgets"}, highest_known=100)


def _rules() -> list[rr.ReferenceRule]:
    rules = list(rr.default_rules())
    for path in sorted(SAMPLES.glob("*.json")):
        extractors = json.loads(path.read_text(encoding="utf-8"))["profile"]["extractors"]
        rules += [rr.ReferenceRule.model_validate(e) for e in extractors if "default" not in e]
    rules += [
        rr.ReferenceRule.model_validate(
            {
                "id": f"adversarial_{i}",
                "pattern": f"(?P<value>{pattern})",
                "address": {"template": "ref://{value}", "context": "none"},
                "output": [{"type": "link", "relation": "references"}],
            }
        )
        for i, pattern in enumerate(adversarial_re2.PATTERNS)
    ]
    return rules


RULES = _rules()


@pytest.mark.parametrize("name", sorted(adversarial_re2.inputs()))
@pytest.mark.parametrize("r", RULES, ids=lambda r: r.id)
def test_a_rule_finishes_a_mebibyte_within_the_bound(r: rr.ReferenceRule, name: str) -> None:
    text = adversarial_re2.inputs()[name]
    assert len(text) == adversarial_re2.SIZE
    c = rr.compile(r, context_fields=frozenset(CONTEXT.container))
    best = float("inf")
    for _ in range(3):
        started = time.process_time()
        rr.match(c, rr.prepare(text), CONTEXT, rr.Budget(500, 2_000))
        best = min(best, time.process_time() - started)
    assert best <= BOUND_S, f"{r.id} on {name}: {best * 1000:.0f} ms"


def test_every_shipped_rule_compiles_below_the_program_bound() -> None:
    for r in rr.default_rules():
        assert rr.compile(r, context_fields=frozenset(CONTEXT.container)).regex.programsize < (
            rr.PROGRAM_SIZE_MAX
        )
