"""The dashboard's card words and bounds are the server's: frontend/src/lib/catalogCard.ts
words each tier, clock state, authority grade, capability word and lint rule the server
sends, offers an item tag input only on the item types the server tags, and checks a tag,
a description and the examples against the server's bounds before a save, so an Edit card
dialog never offers what a save refuses; frontend/src/lib/sourceContract.ts orders the
mode ladder as the server does. Read as text, a regex over the TypeScript files."""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

from server.core.evidence import Authority
from server.knowledge.domain import catalog_card, modes
from server.knowledge.domain.catalog_card import LintRule
from server.knowledge.domain.modes import ClockState, QualityTier
from server.knowledge.domain.source_contract import Word

_LIB = Path(__file__).resolve().parents[2] / "frontend/src/lib"
CARD_TS = (_LIB / "catalogCard.ts").read_text()
CONTRACT_TS = (_LIB / "sourceContract.ts").read_text()


def _keys(name: str) -> set[str]:
    """The keys of the record constant `name`."""
    m = re.search(rf"^export const {name}\b[^=]*= \{{\n(.*?)^\}};", CARD_TS, re.M | re.S)
    assert m, f"{name} not found in frontend/src/lib/catalogCard.ts"
    return set(re.findall(r"^  (\w+):", m.group(1), re.M))


def _strings(name: str) -> list[str]:
    """The strings of the array constant `name`, in order."""
    m = re.search(rf"^export const {name}\b[^=]*= \[(.*?)\];", CARD_TS, re.M | re.S)
    assert m, f"{name} not found in frontend/src/lib/catalogCard.ts"
    return re.findall(r'"([^"]*)"', m.group(1))


def _const(name: str) -> str:
    m = re.search(rf"^(?:export )?const {name} = (.+);$", CARD_TS, re.M)
    assert m, f"{name} not found in frontend/src/lib/catalogCard.ts"
    return m.group(1)


# Fails when a tier, clock state, authority grade, capability word or lint rule the
# server sends has no words in the dashboard, or the dashboard words a code the server no
# longer sends.
def test_every_code_the_server_sends_has_its_words() -> None:
    assert _keys("TIER_WORDS") == set(get_args(QualityTier))
    assert _keys("CLOCK_WORDS") == set(get_args(ClockState))
    assert _keys("AUTHORITY_WORDS") == set(get_args(Authority))
    assert _keys("ADVICE_WORDS") == set(get_args(LintRule))
    assert _keys("WORD_LABELS") == set(get_args(Word))


# Fails when the dialog offers a tag input on an item type the server refuses
# `item_not_taggable`, or checks tags and texts against other bounds than the server's.
def test_the_dialogs_checks_are_the_servers() -> None:
    assert tuple(_strings("TAGGABLE_ITEM_TYPES")) == catalog_card.TAGGABLE_ITEM_TYPES
    assert tuple(_strings("RESERVED_PREFIXES")) == catalog_card.RESERVED_PREFIXES
    assert _const("RESERVED_PREFIX_START") == f'"{catalog_card.RESERVED_PREFIX_START}"'
    assert _const("TAG_RE") == f"/{catalog_card.TAG_RE.pattern}/"
    for name in ("DESCRIPTION_MAX", "ITEM_DESCRIPTION_MAX", "TAGS_MAX", "EXAMPLES_MAX"):
        assert _const(name) == str(getattr(catalog_card, name)), name


# Fails when the Contract section's admin choice offers the rungs in another order than
# the server's ladder, so it would offer a rung above the capability ceiling.
def test_the_rung_ladder_is_the_servers() -> None:
    m = re.search(r"^export const RUNG_ORDER = \[(.*?)\] as const;", CONTRACT_TS, re.M)
    assert m, "RUNG_ORDER not found in frontend/src/lib/sourceContract.ts"
    assert tuple(re.findall(r'"([^"]*)"', m.group(1))) == modes.ORDER
