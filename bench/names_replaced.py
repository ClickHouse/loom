"""Which notes `names_replaced` marks after a decision was replaced, on a labelled set.

`bench/datasets/names_replaced.json` holds cases: a decision's text (`old`), what stands in
its place (`new`, null for a decision set aside), the live decisions written after the
replacement (`others`), and six notes written before it. A note's label answers one question
from the two texts and the note alone: would you look at this note again before relying on
it (`worth`, else `not`)? The notes of `held_out` are labelled twice, the second time by a
labeller who wrote none of them and sees neither the first label nor the marks. In a
`rewording` nothing was replaced: the same decision is said again with a word less. A case
from a public decision record names it in `source`, its text shortened.

The harness runs the server's own functions, with no server and no model: the names the
replacement dropped (`replaced_names.dropped`), whether a note uses one as in force
(`names_replaced.candidates`), and whether another decision still does (`uses`, `tells`).
What needs a store (who confirmed a note, how many memories use a name) is not scored. It
prints, by split and kind of change:

  marks   the notes marked
  worth   the share of those labelled `worth`, with its 95% Wilson interval
  missed  the notes labelled `worth` that no mark is on

for the rule as served, for the rule that reads no `others`, and for the one under which
any word the new text no longer has counts as dropped. A third of each kind of the first 60
cases, the first by the SHA-256 of the id, is `held_out`, and so is every case added since:
the words and patterns of `replaced_names` are changed on the marks of `build` alone, and
each change adds held-out cases it has not seen.

  PYTHONPATH=$PWD .venv/bin/python bench/names_replaced.py          # print the numbers
  PYTHONPATH=$PWD .venv/bin/python bench/names_replaced.py --wrong  # the false marks of `build` too
  PYTHONPATH=$PWD .venv/bin/python bench/names_replaced.py --write  # and store the numbers

The numbers are in `bench/datasets/names_replaced.numbers.json`;
`tests/unit/test_bench_names_replaced.py` fails when they are not what this prints.
"""

from __future__ import annotations

import argparse
import json
import math
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bench.regression_record_grade import ratio, wilson
from server.memory.app.names_replaced import (
    Candidate,
    Judged,
    Listed,
    Noted,
    Replacement,
    candidates,
    tells,
    uses,
)
from server.memory.app.upstream import RowRef
from server.memory.domain.replaced_names import SHORT, Name, dropped, printed, sentence
from server.memory.store.names_replaced import NamingRow, ReplacedRow

DATASETS = Path(__file__).resolve().parent / "datasets"
CASES = DATASETS / "names_replaced.json"
NUMBERS = DATASETS / "names_replaced.numbers.json"
# The rule, and what it leaves out: `others`, and that a new text must say or bring a name.
RULES = {
    "served": {},
    "others_unread": {"read_others": False},
    "any_dropped_word": {"any_word": True},
}
KINDS = ("new_text", "superseded", "set_aside", "rewording")
# A name of its own put before a new text, so that every word it leaves out counts.
_NEW_NAME = "`zz_new_name`. "
_AT = datetime(2026, 12, 3, tzinfo=UTC)
_LATER = int((_AT + timedelta(days=1)).timestamp()) * 10**9
_DECISION = RowRef("acme", "a", "-", "-", "decisions/replaced")


@dataclass(frozen=True, slots=True)
class Scored:
    """One note of a case, and the mark it takes ("" for none)."""

    case: str
    split: str
    kind: str
    key: str
    worth: bool
    mark: str


def _names(case: dict[str, Any], any_word: bool) -> list[Name]:
    new = case["new"]
    return dropped(case["old"], f"{_NEW_NAME}{new}" if any_word and new else new)


def _listed(case: dict[str, Any], names: list[Name]) -> Listed:
    """The list a namespace with this one replacement has."""
    row = ReplacedRow(_DECISION[1:], "replaced", 2, 0, 2)
    replacement = Replacement(
        decision=_DECISION,
        memory_id=row.memory_id,
        version=1,
        stood=_AT,
        at=_AT,
        change="set_aside" if case["change"] == "set_aside" else "replaced",
        stands=_DECISION,
        stands_id=row.memory_id,
        stands_sha="",
        repos=(),
        names=tuple(names),
    )
    return Listed({(row.key, row.memory_id): Judged(row, (replacement,))}, math.inf)


def _others(case: dict[str, Any]) -> list[NamingRow]:
    """The decisions written after the replacement, as the store reads them."""
    return [
        NamingRow(("a", "-", "-", f"decisions/other-{i}"), "decision", (), _LATER, json.dumps(text))
        for i, text in enumerate(case["others"])
    ]


def scored(
    cases: Iterable[dict[str, Any]], *, any_word: bool = False, read_others: bool = True
) -> Iterator[Scored]:
    """Each note of `cases` as the server's text rule judges it."""
    for case in cases:
        held = _listed(case, _names(case, any_word))
        others = _others(case) if read_others else []
        for note in case["notes"]:
            ref = _DECISION._replace(memory_key=note["key"])
            stored = json.dumps(note["text"], ensure_ascii=False)
            row = Noted(ref, stored, note["memory_type"], (), "final", dated=False)
            found = (c for c in candidates(row, held) if tells(c, uses(c.name, others)))
            yield Scored(
                case["id"],
                case["split"],
                case["change"],
                note["key"],
                note["label"] == "worth",
                next(map(_short, found), ""),
            )


def _short(c: Candidate) -> str:
    r = c.replacement
    return sentence(
        SHORT,
        name=printed(c.shown),
        about=printed(c.name.shown),
        change=r.change,
        at=r.at,
        now=_AT,
        namespace=r.stands.namespace,
        memory_key=r.stands.memory_key,
    )


def tally(notes: Iterable[Scored]) -> dict[str, Any]:
    """The numbers of some notes."""
    notes = list(notes)
    marked = [n for n in notes if n.mark]
    worth = sum(n.worth for n in marked)
    return {
        "notes": len(notes),
        "marks": len(marked),
        "worth": worth,
        "share": ratio(worth, len(marked)),
        "share_ci95": wilson(worth, len(marked)),
        "missed": sum(n.worth and not n.mark for n in notes),
    }


def score(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """The numbers by rule, split and kind."""
    out: dict[str, Any] = {}
    for rule, leaves_out in RULES.items():
        notes = list(scored(cases, **leaves_out))
        out[rule] = {
            split: {"all": tally(n for n in notes if n.split == split)}
            | {
                kind: tally(n for n in notes if (n.split, n.kind) == (split, kind))
                for kind in KINDS
            }
            for split in ("build", "held_out")
        }
    return out


def load() -> list[dict[str, Any]]:
    return json.loads(CASES.read_text())["cases"]


def render(numbers: dict[str, Any]) -> str:
    lines = [f"{'':42}{'marks':>6}{'worth':>7}  {'95%':<15}{'missed':>6}"]
    for rule, splits in numbers.items():
        for split, kinds in splits.items():
            for kind, n in kinds.items():
                share = "-" if n["share"] is None else f"{n['share']:.2f}"
                low, high = n["share_ci95"]
                lines.append(
                    f"{f'{rule} {split} {kind}':42}{n['marks']:>6}{share:>7}  "
                    f"{f'{low:.2f} to {high:.2f}':<15}{n['missed']:>6}"
                )
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--wrong", action="store_true", help="print the false marks of `build`")
    ap.add_argument("--write", action="store_true", help=f"store the numbers in {NUMBERS.name}")
    args = ap.parse_args()
    cases = load()
    numbers = score(cases)
    print(render(numbers))
    if args.wrong:
        for n in scored(cases):
            if n.mark and not n.worth and n.split == "build":
                print(f"{n.case} {n.key}: {n.mark}")
    if args.write:
        NUMBERS.write_text(json.dumps(numbers, indent=1) + "\n")


if __name__ == "__main__":
    main()
