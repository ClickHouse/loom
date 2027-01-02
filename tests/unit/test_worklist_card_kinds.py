"""The dashboard's Worklist card has a section for every kind `namespace.worklist`
declares (`server.memory.domain.worklist.KINDS`) and for no other: the keys of `KINDS` in
frontend/src/views/assistant/cards/WorklistBody.tsx are the server's kinds. A kind with no
section shows by its words and its rows open nothing. The dashboard page names the
card's first section by the heading of the first kind, and the namespaces page's row of
the op names that kind in words. The dashboard page's number for the rows List all reads
is the largest `limit` the op takes. Read as text, a regex over the TypeScript files; the
sections of the Review queue's Other tab are held to the page in
frontend/src/views/admin/ReviewQueue.test.tsx, which reads the tab's kinds as values."""

from __future__ import annotations

import re
from pathlib import Path

from server.identity.api.models_worklist import NamespaceWorklistInput
from server.memory.domain.worklist import KINDS
from tests.unit._page_lists import field_bound, record_keys

ROOT = Path(__file__).resolve().parents[2]
_CARD = "frontend/src/views/assistant/cards/WorklistBody.tsx"
CARD_TSX = (ROOT / _CARD).read_text(encoding="utf-8")
PAGE = (ROOT / "docs/features/dashboard.md").read_text(encoding="utf-8")
NAMESPACES = (ROOT / "docs/features/namespaces-and-sharing.md").read_text(encoding="utf-8")


def _sections() -> list[str]:
    """The kinds the card's `KINDS` record has a section for, in the file's order."""
    return record_keys(_CARD, "KINDS")


def _heading(kind: str) -> str:
    """The card's heading for `kind`: the string its section's `label` is. A label that is
    a constant or a `docsText` key is not followed to its words."""
    m = re.search(rf'^  {kind}: \{{\s*(?://[^\n]*\s*)*label: "([^"\n]*)",', CARD_TSX, re.M)
    assert m, (
        f"the section of {kind} in {_CARD} starts with no string label, the one form "
        "`_heading` reads. Teach it the label's form: a constant by its `export const` line "
        "in the module the card imports it from, a `docsText` key by the key's line of "
        "`DOCS_TEXT` in frontend/src/lib/docsText.ts"
    )
    return m[1]


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def test_the_card_has_a_section_for_every_kind_the_server_declares() -> None:
    """Fails when `KINDS` gains a kind the card has no section for: the card would head
    it by its words, and its rows would open nothing."""
    sections = set(_sections())
    missing = [k.kind for k in KINDS if k.kind not in sections]
    assert not missing, f"no section in {_CARD} for: {', '.join(missing)}"


def test_the_card_has_no_section_for_a_kind_the_server_does_not_declare() -> None:
    """Fails when the card keeps a section for a kind the server does not declare, which
    no answer names."""
    declared = {k.kind for k in KINDS}
    unknown = [name for name in _sections() if name not in declared]
    assert not unknown, f"{_CARD} has a section for: {', '.join(unknown)}"


def test_the_pages_name_the_first_kind_of_the_fixed_order() -> None:
    """Fails when `KINDS` is reordered and a page still says the order starts with another
    kind: the Worklist card paragraph of the dashboard page names the first section by its
    heading, and the row of `namespace.worklist` on the namespaces page the kind in words."""
    first = KINDS[0].kind
    assert f"in the worklist's fixed order, which starts with {_heading(first)} (" in _flat(PAGE)
    words = first.replace("_", " ")
    assert f"by kind in a fixed order that starts with the {words}" in NAMESPACES


def test_the_page_holds_the_most_rows_list_all_reads() -> None:
    """Fails when the op's largest `limit` changes and the dashboard page still gives the
    old one for the rows **List all** reads: where it states the limit, and in its example
    of a kind cut at it."""
    limit = field_bound(NamespaceWorklistInput, "limit", "le")
    page = _flat(PAGE)
    assert f"which reads that kind again, up to the {limit} rows the operation serves" in page
    assert f'more than those reads "Showing the first {limit} of ' in page
