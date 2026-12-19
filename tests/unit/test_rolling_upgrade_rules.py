"""`docs/architecture/rolling-upgrades.md` against itself: every rule stands in the list
under `## The rules`, the list is numbered from 1 with no gap and no number twice, and
every rule ends its sentence. Code and tests cite a rule by its number, and a reader of
the list reaches no rule that stands under another heading. Each check reads a page and
returns its faults, so the last case can hand it a wrong page."""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.unit._docs_tables import section

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "docs/architecture/rolling-upgrades.md"
HEADING = "## The rules"

# The line that starts a rule: its number and a full stop at the start of a line.
_RULE = re.compile(r"^(\d+)\. .*$", re.MULTILINE)
# Where a rule's text stops: the next rule or the next section.
_NEXT = re.compile(r"^(?:\d+\. |## )", re.MULTILINE)


def _rules(text: str) -> list[tuple[int, str, str]]:
    """Each rule of `text` as its number, its first line and its last line that is not
    blank."""
    found = []
    for start in _RULE.finditer(text):
        end = _NEXT.search(text, start.end())
        body = text[start.start() : end.start() if end else len(text)]
        found.append((int(start.group(1)), start.group(0), body.rstrip().rsplit("\n", 1)[-1]))
    return found


def list_faults(page: Path) -> list[str]:
    """The rules that stand outside the list, and the rules of the list whose number is
    not one more than that of the rule before them; the first is rule 1."""
    listed = section(page, HEADING)
    outside = _rules(page.read_text(encoding="utf-8").replace(listed, "", 1))
    faults = [f"outside the list: {first}" for _, first, _ in outside]
    numbers = [0, *(number for number, _, _ in _rules(listed))]
    faults += [
        f"rule {number} follows rule {before}"
        for before, number in itertools.pairwise(numbers)
        if number != before + 1
    ]
    return faults


def ending_faults(page: Path) -> list[str]:
    """The rules whose last line does not end with a full stop."""
    return [
        f"rule {number} ends: {last.strip()}"
        for number, _, last in _rules(page.read_text(encoding="utf-8"))
        if not last.endswith(".")
    ]


def test_every_rule_is_in_the_list_numbered_once_in_order() -> None:
    """Fails when a rule stands under another heading than the list's, when a number of
    the list stands twice or is skipped, or when the list does not start at 1."""
    # A renamed heading or another rule form must not leave this case reading nothing.
    assert len(_rules(section(PAGE, HEADING))) > 500
    assert list_faults(PAGE) == []


def test_every_rule_ends_its_sentence() -> None:
    """Fails when the last line of a rule does not end with a full stop: a merge of two
    changes that both append a rule can cut the last words of the rule above."""
    assert ending_faults(PAGE) == []


def _page(*rules: str, after: str = "") -> str:
    """A page whose list holds `rules`, with `after` under the heading that follows."""
    return f"# A page\n\n{HEADING}\n\n" + "\n".join(rules) + f"\n## What checks them\n\n{after}"


_FIRST = "1. **A first rule** (no migration): N reads it\n   and so does N-1.\n"
_SECOND = "2. **A second rule** (no migration): N writes it.\n"
_CUT = "2. **A second rule** (no migration): the gate does\n"


@pytest.mark.parametrize(
    ("check", "page"),
    [
        (list_faults, _page(_FIRST, _SECOND, after="A bullet.\n\n3. **A third rule** holds.\n")),
        (list_faults, _page(_FIRST, _SECOND, after="3. A third rule with no bold title holds.\n")),
        (list_faults, _page(_FIRST, _SECOND, _SECOND)),
        (ending_faults, _page(_FIRST, _CUT, after="It checks each rule.\n")),
        (ending_faults, _page(_FIRST, _CUT, "3. A third rule with no bold title holds.\n")),
    ],
    ids=["misplaced", "misplaced-untitled", "repeated", "cut", "cut-before-untitled"],
)
def test_the_checks_name_a_misplaced_rule_a_repeated_number_and_a_cut_sentence(
    check: Callable[[Path], list[str]], page: str, tmp_path: Path
) -> None:
    made_up = tmp_path / "page.md"
    made_up.write_text(page, encoding="utf-8")
    assert len(check(made_up)) == 1
