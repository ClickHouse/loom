"""The dashboard's card words and bounds are the server's: frontend/src/lib/catalogCard.ts
words each tier, clock state, authority grade, capability word and lint rule the server
sends, offers an item tag input only on the item types the server tags, and checks a tag,
a description and the examples against the server's bounds before a save, so an Edit card
dialog never offers what a save refuses; frontend/src/lib/sourceContract.ts orders the
mode ladder and bounds a rung's amount as the server does; the deletion action's help in
frontend/src/lib/docsText.ts is the field's description; and the Catalogue's read in
frontend/src/api/catalog.ts names every part a card shows. Read as text, a regex over the
TypeScript files."""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

from server.core.evidence import Authority
from server.knowledge.api.models_catalog import CATALOG_FIELDS
from server.knowledge.api.models_contract import DeletionLagActionField, RungChoice
from server.knowledge.domain import catalog_card, modes
from server.knowledge.domain.catalog_card import LintRule
from server.knowledge.domain.modes import ClockState, QualityTier
from server.knowledge.domain.source_contract import Word

_SRC = Path(__file__).resolve().parents[2] / "frontend/src"
CARD_TS = (_SRC / "lib/catalogCard.ts").read_text()
CONTRACT_TS = (_SRC / "lib/sourceContract.ts").read_text()
DOCS_TS = (_SRC / "lib/docsText.ts").read_text()
CATALOG_TS = (_SRC / "api/catalog.ts").read_text()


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


# Fails when the admin choice takes a rolling window's days or a cache's time to live
# within other bounds than the server's: a value it refuses would read as a field this
# server does not apply.
def test_the_rung_amounts_are_the_servers() -> None:
    props = RungChoice.model_json_schema()["properties"]
    for rung, field in (("rolling", "days"), ("cache", "ttl_s")):
        m = re.search(rf"^  {rung}: {{[^}}]*min: ([\d_]+), max: ([\d_]+),", CONTRACT_TS, re.M)
        assert m, f"RUNG_AMOUNT.{rung} not found in frontend/src/lib/sourceContract.ts"
        bound = next(b for b in props[field]["anyOf"] if b.get("type") == "integer")
        assert (int(m.group(1)), int(m.group(2))) == (bound["minimum"], bound["maximum"]), rung


# Fails when the deletion action's help in the Contract section says other words than the
# field's description, which the operation reference and MCP give.
def test_the_deletion_action_help_is_the_fields_description() -> None:
    m = re.search(r'^  "ui\.contract\.deletion_lag_action\.help":\s*"([^"]*)",$', DOCS_TS, re.M)
    assert m, "ui.contract.deletion_lag_action.help not found in frontend/src/lib/docsText.ts"
    described = get_args(DeletionLagActionField)[1].description
    assert m.group(1).casefold() in described.casefold()


# The parts of a card the dashboard does not show: the progress reads every namespace's
# pass records, so the Catalogue's read leaves it out.
_UNSHOWN = frozenset({"progress"})


# Fails when the Catalogue's read names other parts than a card shows: a part the server
# adds would be left off every card, one it drops would be refused, and without
# `contract`, which a read that names no part leaves out, no card would show its link
# pattern.
def test_the_catalogue_reads_every_part_a_card_shows() -> None:
    m = re.search(r"^export const CARD_FIELDS = \[(.*?)\] as const;", CATALOG_TS, re.M | re.S)
    assert m, "CARD_FIELDS not found in frontend/src/api/catalog.ts"
    named = tuple(re.findall(r'"([^"]*)"', m.group(1)))
    assert named == tuple(f for f in CATALOG_FIELDS if f not in _UNSHOWN)
    assert "contract" in named
