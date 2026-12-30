"""The dashboard's Worklist card has a section for every kind `namespace.worklist`
declares (`server.memory.domain.worklist.KINDS`) and for no other: the keys of `KINDS` in
frontend/src/views/assistant/cards/WorklistBody.tsx are the server's kinds. A kind with no
section shows under its wire name and its rows open nothing. Read as text, a regex over
the TypeScript file."""

from __future__ import annotations

import re
from pathlib import Path

from server.memory.domain.worklist import KINDS

_CARD = "frontend/src/views/assistant/cards/WorklistBody.tsx"
CARD_TSX = (Path(__file__).resolve().parents[2] / _CARD).read_text()


def _sections() -> list[str]:
    """The kinds the card's `KINDS` record has a section for, in the file's order."""
    m = re.search(r"^const KINDS: Record<string, KindSpec> = \{\n(.*?)^\};", CARD_TSX, re.M | re.S)
    assert m, f"KINDS not found in {_CARD}"
    return re.findall(r"^  (\w+): ", m.group(1), re.M)


def test_the_card_has_a_section_for_every_kind_the_server_declares() -> None:
    """Fails when `KINDS` gains a kind the card has no section for: the card would head
    it by its wire name, and its rows would open nothing."""
    sections = set(_sections())
    missing = [k.kind for k in KINDS if k.kind not in sections]
    assert not missing, f"no section in {_CARD} for: {', '.join(missing)}"


def test_the_card_has_no_section_for_a_kind_the_server_does_not_declare() -> None:
    """Fails when the card keeps a section for a kind the server does not declare, which
    no answer names."""
    declared = {k.kind for k in KINDS}
    unknown = [name for name in _sections() if name not in declared]
    assert not unknown, f"{_CARD} has a section for: {', '.join(unknown)}"
