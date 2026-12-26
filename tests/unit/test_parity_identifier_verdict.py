"""The identifier verdict the read-surface regression test and the parity replay gate on,
with decoys gated as that test gates them: every expected hit found and no decoy, or the
verdict is not `pass`. `bench._gate` serves the rule from the SDK package on first access,
so a bench that never asks for it imports no SDK."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import loom.parity.identifiers
import pytest
from loom.parity.identifiers import identifier_case, identifier_verdict, is_decoy

from bench import _gate
from tests.fixtures.read_surface import WHOLE_ID_DECOY, WHOLE_ID_MATCH, WHOLE_ID_NEEDLE

ROOT = Path(__file__).resolve().parents[2]
IDS = (WHOLE_ID_NEEDLE,)
CLEAN = "the gateway header x-ab-12 is rotated every quarter"


def test_every_expected_hit_found_and_no_decoy_passes() -> None:
    case = identifier_case("q1", IDS, ["h1", "h2"], [("h1", CLEAN), ("h2", CLEAN)])
    verdict = identifier_verdict({"identifier": [case]}, gate_decoys=True)
    assert verdict.verdict == "pass"
    assert [(c.cell, c.recall) for c in verdict.cells] == [("identifier", 1.0)]


def test_a_lost_expected_hit_fails_and_names_its_rank() -> None:
    case = identifier_case("q1", IDS, ["h1", "h2"], [("h1", CLEAN)])
    assert case.misses == ((2, "h2"),)
    assert identifier_verdict({"identifier": [case]}, gate_decoys=True).verdict == "fail"


def test_a_hit_outside_the_expected_set_is_no_miss() -> None:
    """A hit that holds the identifier whole and is not expected, such as a baseline hit no
    longer upstream, costs no recall and is no decoy."""
    case = identifier_case("q1", IDS, ["h1"], [("h3", CLEAN), ("h1", CLEAN)])
    assert (case.recall, case.misses, case.decoys) == (1.0, (), ())
    assert identifier_verdict({"identifier": [case]}, gate_decoys=True).verdict == "pass"


def test_a_cited_decoy_fails_at_rank_zero() -> None:
    case = identifier_case(
        "q1", IDS, ["h1"], [("h1", CLEAN)], cited=[("h9", "the log holds x-ab-123")]
    )
    assert case.decoys == ((0, "h9", 0),)
    verdict = identifier_verdict({"identifier": [case]}, gate_decoys=True)
    assert (verdict.verdict, verdict.decoys) == ("fail", 1)
    # a text that also holds the identifier whole is no decoy
    mixed = identifier_case(
        "q2", IDS, ["h1"], [("h1", CLEAN)], cited=[("h9", "ends x-ab-12. then x-ab-123")]
    )
    assert mixed.decoys == ()


def test_the_whole_identifier_table_holds_through_the_decoy_test() -> None:
    """The texts the server's whole-identifier filter is tested on: the matches are whole,
    the decoys hold the needle only inside a longer identifier."""
    assert not [text for text in WHOLE_ID_MATCH if is_decoy(text, WHOLE_ID_NEEDLE)]
    assert [text for text in WHOLE_ID_DECOY if is_decoy(text, WHOLE_ID_NEEDLE)] == list(
        WHOLE_ID_DECOY
    )


def test_nothing_measured_is_not_applicable_which_is_no_pass() -> None:
    assert identifier_verdict({}, gate_decoys=True).verdict == "not_applicable"
    empty = identifier_case("q1", IDS, [], [("h1", CLEAN)])
    verdict = identifier_verdict({"identifier": [empty]}, gate_decoys=True)
    assert verdict.verdict == "not_applicable" != "pass"


@pytest.mark.parametrize(
    "name", ["identifier_case", "identifier_verdict", "IdentifierCase", "IdentifierVerdict"]
)
def test_the_bench_gate_serves_the_sdk_rule(name: str) -> None:
    assert getattr(_gate, name) is getattr(loom.parity.identifiers, name)
    assert name in _gate.__all__


def test_the_bench_gate_imports_no_sdk_until_the_rule_is_read() -> None:
    """Isolated mode leaves the SDK off the path, as a bench run as a script finds it, so
    the second line also covers the gate's fallback to the checkout's SDK."""
    code = (
        f"import sys; sys.path.insert(0, {str(ROOT)!r}); import bench._gate as g; "
        "print('loom' in sys.modules); g.identifier_verdict; print('loom' in sys.modules)"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True, timeout=60
    )
    assert out.stdout.split() == ["False", "True"], out.stderr
