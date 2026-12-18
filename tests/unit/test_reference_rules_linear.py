"""Each reference rule here finishes a 1 MiB adversarial input within 100 ms of CPU
time, so a test running beside it does not count: the shipped rules, every profile
sample's rules, backtracking-prone patterns, patterns that stress RE2's DFA and a rule
whose exclusions sit at their bounds, over the inputs of
tests/fixtures/links/adversarial_re2.py. RE2 is linear in the input for any program;
the program bound, the match bound and the scan budget keep the constant small. A
pattern whose DFA outgrows its memory bound runs on RE2's NFA instead, still linear but
slower (docs/architecture/links.md#linear-time), so the bound holds for these rules,
not for every rule."""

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


def _stress_rules() -> list[rr.ReferenceRule]:
    """The DFA patterns wrapped as rules, and a rule whose negative patterns and
    negation window are at their bounds."""
    rules = [
        rr.ReferenceRule.model_validate(
            {
                "id": f"dfa_{i}",
                "pattern": f"(?P<value>{pattern})",
                "address": {"template": "ref://{value}", "context": "none"},
                "output": [{"type": "link", "relation": "references"}],
            }
        )
        for i, pattern in enumerate(adversarial_re2.DFA_PATTERNS)
    ]
    rules.append(
        rr.ReferenceRule.model_validate(
            {
                "id": "full_exclusions",
                "pattern": r"#(?P<value>\d+)",
                "case_sensitive": False,
                "address": {"template": "ref://{value}", "context": "none"},
                "exclusions": {
                    "negative_patterns": list(adversarial_re2.NEGATIVE_PATTERNS),
                    "negation_window": {
                        "terms": list(adversarial_re2.NEGATION_TERMS),
                        "window_chars": 200,
                    },
                },
                "output": [{"type": "link", "relation": "references"}],
            }
        )
    )
    return rules


STRESS = _stress_rules()
RULES = _rules() + STRESS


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


def test_the_stress_rules_sit_near_the_program_bound() -> None:
    # Near the bound, or the stress rules would not show what the bound allows.
    floor = rr.PROGRAM_SIZE_MAX * 9 // 10
    dfa, _, negatives = (rr.compile(r) for r in STRESS)
    assert floor < dfa.regex.programsize <= rr.PROGRAM_SIZE_MAX
    assert floor < negatives.negative.ProgramSize() <= rr.PROGRAM_SIZE_MAX
