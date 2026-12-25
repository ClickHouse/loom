"""A native kind proves `person_listing` only by the verdict of its committed live set: the
release's entry, the kind's declared words, its capability cell and the source contract
page's row all read `live/verdict.json`, and a kind with no live set proves nothing.

The live set and the four places land in one change, in either order with the code that
reads them: this test fails until they agree."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain import kinds, sources
from server.knowledge.domain.native_proof import (
    NATIVE_PERSON_LISTING,
    NATIVE_PROVEN,
    NativePersonListing,
)
from server.knowledge.domain.source_contract import (
    ACCESS_WORDS,
    NAMESPACE_COPIES,
    NATIVE_WORDS,
    PERSON_LISTING,
)

ROOT = Path(__file__).resolve().parents[2]
SETS = ROOT / "source_worker" / "tests" / "fixtures" / "person_listing"
PAGE = ROOT / "docs" / "architecture" / "source-contract.md"


def _verdicts() -> dict[str, dict[str, Any]]:
    """{kind: its live set's verdict} for each kind directory holding one."""
    return {
        path.parents[1].name: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(SETS.glob("*/live/verdict.json"))
    }


VERDICTS = _verdicts()
RECORDED = sorted(p.name for p in SETS.iterdir() if p.is_dir())  # kinds with recorded sets
KINDS = sorted({*NATIVE_WORDS, *RECORDED})


def _entry(verdict: dict[str, Any]) -> NativePersonListing:
    proven = verdict["outcome"] == "proven"
    return NativePersonListing(
        proven=proven,
        reason="" if proven else f"failed:{verdict['probe']}:{verdict['rule']}",
        enumeration_complete=verdict["enumeration_complete"] if proven else None,
    )


def _rows() -> dict[str, tuple[str, str, str]]:
    """{kind: (result, enumeration, set)} from the page's person listing results."""
    section = PAGE.read_text(encoding="utf-8").split("## Person listing", 1)[1]
    table = section.split("### Results", 1)[1].split("\n## ", 1)[0]
    rows = re.findall(r"^\| `([a-z]+)` +\| (.+?) +\| (.+?) +\| (.+?) +\|$", table, re.MULTILINE)
    return {kind: (result, enumeration, held) for kind, result, enumeration, held in rows}


def _row(verdict: dict[str, Any] | None) -> tuple[str, str]:
    """The result and enumeration a verdict's row reads."""
    if verdict is None:
        return "not run", "—"
    if verdict["outcome"] != "proven":
        return f"failed: {verdict['probe']} ({verdict['rule']})", "—"
    return "proven", "complete" if verdict["enumeration_complete"] else "incomplete"


@pytest.mark.parametrize("kind", KINDS)
def test_a_kind_proves_person_listing_as_its_live_set_says(kind: str) -> None:
    """Fails when the release's entry, the declared words or the capability cell differ
    from the committed verdict, or name a verdict no live set holds."""
    verdict = VERDICTS.get(kind)
    entry = NATIVE_PERSON_LISTING.get(kind)
    spec = kinds.spec(kind)
    cell = spec.capabilities[PERSON_LISTING] if spec is not None else "-"
    if verdict is None:
        assert entry is None
        assert PERSON_LISTING not in NATIVE_WORDS.get(kind, frozenset())
        assert cell == "-"
        return
    assert spec is not None, f"{kind} has a live set and no kind spec"
    assert entry == _entry(verdict)
    assert (PERSON_LISTING in NATIVE_WORDS[kind]) is entry.proven
    assert cell == ("Y" if entry.proven else "N")


@pytest.mark.parametrize("kind", RECORDED)
def test_the_pages_row_reads_the_live_verdict(kind: str) -> None:
    """Every kind the recorder holds sets of has a row: `not run` until its live set is
    committed, then the verdict's."""
    rows, verdict = _rows(), VERDICTS.get(kind)
    assert kind in rows, f"{kind} has recorded sets and no row in the results table"
    result, enumeration, held = rows[kind]
    assert (result, enumeration) == _row(verdict)
    assert (held == "—") is (verdict is None)


def test_no_release_proof_through_the_ci_adapters_holds_the_word() -> None:
    """The adapters replay one credential, which cannot prove a per-person word."""
    assert all(PERSON_LISTING not in proven for proven in NATIVE_PROVEN.values())
    assert set(NATIVE_PERSON_LISTING) <= set(VERDICTS)


def test_the_access_words_key_the_registrys_access_values() -> None:
    assert NAMESPACE_COPIES == sources.NAMESPACE_ACCESS
    assert ACCESS_WORDS[sources.MIRRORED_ACCESS] == "document_permissions"
    assert ACCESS_WORDS["observed"] == PERSON_LISTING
    assert NAMESPACE_COPIES not in ACCESS_WORDS
