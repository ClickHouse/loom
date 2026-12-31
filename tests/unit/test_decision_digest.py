"""A decision's claims and outcome digests (`server.memory.domain.decision_digest`): what
moves each, and what neither reads."""

from __future__ import annotations

import re
from typing import Any

from server.memory.domain.decision_digest import (
    NO_OUTCOME,
    claims_digest,
    normalize,
    outcome_digest,
)

RECORD: dict[str, Any] = {
    "category": "deploy",
    "scenario": "How releases roll out",
    "outcome": "Blue-green behind the proxy",
    "reasoning": "A failed release rolls back in seconds.",
    "alternatives": ["canary — rejected: no traffic split yet", "in place — rejected: downtime"],
    "confidence": 0.8,
    "decision_maker": "human:ana",
    "run_id": "r1",
    "tags": ["deploy"],
}
HEX32 = re.compile(r"[0-9a-f]{32}")


def test_normalize_folds_width_and_whitespace_and_keeps_case() -> None:
    assert normalize("ﬁle  Retry\n") == "file Retry"
    assert normalize(None) == ""
    assert normalize(3) == "3"


def test_claims_ignore_stage_tags_and_order_of_alternatives() -> None:
    other = RECORD | {
        "confidence": 0.3,
        "decision_maker": "human:bo",
        "run_id": "r2",
        "tags": ["deploy", "decision:proposed"],
        "alternatives": list(reversed(RECORD["alternatives"])),
        "scenario": "  How releases\troll out ",
    }
    assert claims_digest(other) == claims_digest(RECORD)
    # Alternatives stored as the record's lines read as the list.
    lines = RECORD | {"alternatives": "\n".join(RECORD["alternatives"])}
    assert claims_digest(lines) == claims_digest(RECORD)


def test_claims_move_with_scenario_outcome_reasoning_or_an_alternative() -> None:
    changed = [
        RECORD | {"scenario": "How hotfixes roll out"},
        RECORD | {"outcome": "Canary behind the proxy"},
        RECORD | {"reasoning": "Rollback is cheap."},
        RECORD | {"alternatives": [*RECORD["alternatives"], "manual — rejected: slow"]},
    ]
    digests = {claims_digest(r) for r in changed}
    assert len(digests) == 4
    assert claims_digest(RECORD) not in digests
    # Case is a claim.
    assert claims_digest(RECORD | {"outcome": "blue-green behind the proxy"}) != claims_digest(
        RECORD
    )


def test_outcome_digest_reads_realized_outcome_and_success() -> None:
    done = RECORD | {"realized_outcome": "Rolled out to all regions"}
    digests = [outcome_digest(done | {"success": s}) for s in (True, False, None)]
    assert len(set(digests)) == 3
    assert all(HEX32.fullmatch(d) for d in digests)
    assert HEX32.fullmatch(claims_digest(done))
    # The outcome is outside the claims, and the claims outside the outcome.
    assert claims_digest(done) == claims_digest(RECORD)
    assert outcome_digest(RECORD | {"scenario": "other"}) == outcome_digest(RECORD)
    # A success that is not a boolean reads as none.
    assert outcome_digest(done | {"success": "yes"}) == digests[2]


# Fixed records and the claims and outcome digests stored for them: an edge holds both,
# and builds compare them.
_WIDE = RECORD | {
    "scenario": "ﬁle  Retry\n",
    "outcome": "日本語 と emoji 🚀",
    "reasoning": "naïve café",
}
_DONE = RECORD | {"realized_outcome": "Rolled back — 2 régions", "success": False}
_PINNED = [
    ({}, "deededb26174112db34661e21947e64e", "c3a310bc2a4f31ef2a14e578090bcd65"),
    (RECORD, "6912ac550d2d89671e9559b50f0eaf08", "c3a310bc2a4f31ef2a14e578090bcd65"),
    (_WIDE, "9645a321bc5c13d121325131033c35c6", "c3a310bc2a4f31ef2a14e578090bcd65"),
    (
        RECORD | {"alternatives": "hotfix\nwait"},
        "5f5b0a10d42f7f84c69fa64015740610",
        "c3a310bc2a4f31ef2a14e578090bcd65",
    ),
    (
        RECORD | {"realized_outcome": "Rolled out to all regions", "success": True},
        "6912ac550d2d89671e9559b50f0eaf08",
        "9f599785dda09d3ba478498e57bac374",
    ),
    (_DONE, "6912ac550d2d89671e9559b50f0eaf08", "b74a0b7739e4463550315e610609e528"),
    (
        RECORD | {"realized_outcome": "Rolled out", "success": "yes"},
        "6912ac550d2d89671e9559b50f0eaf08",
        "e98a2fe5d05c753798d6d9f82a3c967b",
    ),
]


def test_the_digests_of_fixed_records_stay_what_they_are() -> None:
    """Fails when a digest of a record changes: a stored edge holds the digests an
    earlier build computed, so every decision would read as changed."""
    for record, claims, outcome in _PINNED:
        assert (claims_digest(record), outcome_digest(record)) == (claims, outcome)
    assert NO_OUTCOME == "c3a310bc2a4f31ef2a14e578090bcd65"


def test_a_digest_is_computed_over_any_text() -> None:
    """Fails when a digest raises over a text strict UTF-8 cannot encode, half of a
    surrogate pair, or gives it the digest of another text: the text without the half,
    the half's escape as text, or the other half."""
    half = "roll\ud800back"
    others = ["rollback", "roll\\ud800back", "roll\udc00back", "roll\ufffdback"]
    for field, digest in (("reasoning", claims_digest), ("realized_outcome", outcome_digest)):
        own = digest(RECORD | {field: half})
        assert HEX32.fullmatch(own)
        assert own == digest(RECORD | {field: half})
        assert own not in {digest(RECORD | {field: other}) for other in others}
    assert HEX32.fullmatch(claims_digest(RECORD | {"alternatives": [half]}))
