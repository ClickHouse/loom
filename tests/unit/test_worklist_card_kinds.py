"""The dashboard's Worklist card has a section for every kind `namespace.worklist`
declares (`server.memory.domain.worklist.KINDS`) and for no other: the keys of `KINDS` in
frontend/src/views/assistant/cards/WorklistBody.tsx are the server's kinds. A kind with no
section shows under its wire name and its rows open nothing. The dashboard page names the
card's first section by the heading of the first kind, and each section of the Review
queue's Other tab (`OTHER_KINDS` in frontend/src/views/admin/ReviewQueue.tsx) by its
heading. Read as text, a regex over the TypeScript files."""

from __future__ import annotations

import re
from pathlib import Path

from server.memory.domain.worklist import KINDS

ROOT = Path(__file__).resolve().parents[2]
_CARD = "frontend/src/views/assistant/cards/WorklistBody.tsx"
_QUEUE = "frontend/src/views/admin/ReviewQueue.tsx"
CARD_TSX = (ROOT / _CARD).read_text()
PAGE = (ROOT / "docs/features/dashboard.md").read_text(encoding="utf-8")


def _sections() -> list[str]:
    """The kinds the card's `KINDS` record has a section for, in the file's order."""
    m = re.search(r"^const KINDS: Record<string, KindSpec> = \{\n(.*?)^\};", CARD_TSX, re.M | re.S)
    assert m, f"KINDS not found in {_CARD}"
    return re.findall(r"^  (\w+): ", m.group(1), re.M)


def _heading(kind: str) -> str:
    """The card's heading for `kind`, the `label` its section starts with: a string, a
    string constant of frontend/src/lib, or a key of that folder's `DOCS_TEXT`."""
    m = re.search(rf'^  {kind}: \{{\s*(?://[^\n]*\s*)*label: ("[^"\n]*"|[^,\n]+),', CARD_TSX, re.M)
    assert m, f"the section of {kind} in {_CARD} starts with no label"
    said = m.group(1)
    if said.startswith('"'):
        return said[1:-1]
    key = re.fullmatch(r'docsText\("([\w.]+)"\)', said)
    line = (
        rf'^  "{re.escape(key[1])}": "([^"]*)",$' if key else rf'^export const {said} = "([^"]*)";$'
    )
    for path in sorted((ROOT / "frontend/src/lib").glob("*.ts")):
        if found := re.search(line, path.read_text(), re.M):
            return found[1]
    raise AssertionError(f"the label of {kind} in {_CARD} is no string this file reads: {said}")


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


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


def test_the_dashboard_page_names_the_cards_first_section() -> None:
    """Fails when `KINDS` is reordered and the Worklist card paragraph of the dashboard
    page still says the sections start with another kind's."""
    first = _heading(KINDS[0].kind)
    assert f"in the worklist's fixed order, which starts with {first} (" in _flat(PAGE)


def test_the_dashboard_page_names_each_section_of_the_other_tab() -> None:
    """Fails when the Review queue's Other tab lists a kind whose section the Other
    bullet of the dashboard page does not name by its heading, or the bullet names a
    section the tab does not list."""
    listed = re.search(
        r"^export const OTHER_KINDS = \[\n(.*?)^\];", (ROOT / _QUEUE).read_text(), re.M | re.S
    )
    assert listed, f"OTHER_KINDS not found in {_QUEUE}"
    kinds = re.findall(r'"(\w+)"', listed[1])
    named = re.search(r"^- \*\*Other\*\*: [^(]*\(([^)]*)\)", PAGE, re.M)
    assert named, "the Other bullet of docs/features/dashboard.md names no sections"
    assert sorted(re.split(r", | and ", _flat(named[1]))) == sorted(_heading(k) for k in kinds)
