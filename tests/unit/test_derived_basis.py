"""Why a derived row is the person's (`speaker_match.basis_of`): it quotes them when its
text holds a run of their words from its sources, keyed by the org as a preview record
keeps them; it names them, quoting none, when a text names them; else it is neither.

A defect these fail on: a run of another org's record matching, a short phrase taken for
a quote, a row that both quotes and names reported as naming, or the name-only option
deciding a row that quotes."""

from __future__ import annotations

from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import (
    HashedNeedles,
    title_token_hashes,
    title_token_sequences,
)

ORG = "acme"
SAID = "We ship the export on Friday after the review is done"
NEEDLES = title_token_sequences(["Ana Ruiz"], ["ana@example.com"])


def _runs(org: str = ORG) -> frozenset[str]:
    return sm.text_run_hashes(org, [SAID])


def test_a_text_holding_a_run_of_the_persons_words_quotes_them() -> None:
    texts = ["Summary", f"The team agreed: {SAID.lower()}."]
    assert sm.basis_of(ORG, texts, _runs(), NEEDLES) == "quotes"


def test_quoting_wins_over_naming() -> None:
    texts = [f"Ana Ruiz said: {SAID}"]
    assert sm.basis_of(ORG, texts, _runs(), NEEDLES) == "quotes"


def test_a_text_that_names_the_person_and_quotes_none_names_them() -> None:
    assert sm.basis_of(ORG, ["Ana Ruiz will follow up"], _runs(), NEEDLES) == "names"
    hashed = HashedNeedles(ORG, title_token_hashes(ORG, ["Ana Ruiz"], ["ana@example.com"]))
    assert sm.basis_of(ORG, ["Ana Ruiz will follow up"], _runs(), hashed) == "names"


def test_a_text_that_neither_quotes_nor_names_them_is_kept() -> None:
    texts = ["We ship on Friday", "The review is done"]  # each shorter than a run
    assert sm.basis_of(ORG, texts, _runs(), NEEDLES) is None
    assert sm.basis_of(ORG, ["Ana Ruiz will follow up"], _runs(), frozenset()) is None


def test_keyed_runs_match_only_for_the_org_that_recorded_them() -> None:
    texts = [SAID]
    assert sm.basis_of(ORG, texts, _runs("other-org"), frozenset()) is None
    assert sm.basis_of("other-org", texts, _runs("other-org"), frozenset()) == "quotes"


def test_no_recorded_run_quotes_nothing() -> None:
    assert sm.basis_of(ORG, [SAID], frozenset(), frozenset()) is None
