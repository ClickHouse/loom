"""The label a printed memory line carries, the text it prints, and the legend that explains
the labels of a reply.

A line carries at most one parenthetical label, before the memory's text (after the line's
bracketed labels and code note), so a cut from the end never takes it. A section that
prints a label opens with one legend line naming each label it printed. Every legend part
is a sentence that holds no "; " (the prompt-recall hook splits the legend there), has no
final period and names its label word. A scope label (`scope_label`) explains itself and
has no legend part.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from typing import Final

from server.memory.domain import decision_statement, memory_stage
from server.memory.domain.decision_schema import SCHEMA_NAME

UNDECIDED_PART: Final = "undecided: put forward, never decided"
SAID_PART: Final = "said=assistant: said by the assistant, adopted by no user turn"
# Where a line names its writer (`by=…`, "by dana"), that name is whose session saved it.
WRITER_CLAUSE: Final = " (by names whose session saved it, not who said it)"
RULE_PART: Final = "lines marked undecided are not rules: ask the user before acting on one"
# (marker found in a printed label, sentence), in print order.
LEGEND_PARTS: Final[tuple[tuple[str, str], ...]] = (
    ("(undecided", UNDECIDED_PART),
    ("said=assistant", SAID_PART),
    ("(undecided", RULE_PART),
)


def label(stage: str, said_by: str, *, out_of_date: str = "", scope: str = "") -> str:
    """The one parenthetical a line carries, or "". An out-of-date phrase wins, then the
    row's scope label (`scope_label`), then undecided."""
    if out_of_date:
        return f"(out of date: {out_of_date})"
    if scope:
        return scope
    if stage != "undecided":
        return ""
    return "(undecided, said=assistant)" if said_by == "assistant" else "(undecided)"


# What `label_text` removes besides control characters: a label is one parenthetical,
# and the plugin's label lead matches up to the first closing parenthesis.
_LABEL_DROPS: Final = frozenset('()[]"')


def label_text(raw: str, limit: int) -> str:
    """`raw` as a label may print it: whitespace runs folded to one space, parentheses,
    brackets, double quotes and control characters removed, cut to `limit` characters."""
    kept = "".join(
        c
        for c in " ".join(raw.split())
        if c not in _LABEL_DROPS and not unicodedata.category(c).startswith("C")
    )
    return " ".join(kept.split())[:limit].rstrip()


def scope_label(
    scope: str,
    *,
    here: bool,
    branch: str = "",
    owner_is_caller: bool = False,
    owner: str = "",
    written: str = "",
) -> str:
    """The parenthetical of a scoped row, "" for one that applies everywhere. `here`: the
    request's line is the row's (`fact_scope.in_line`); `branch` the row's branch;
    `owner_is_caller`: a person row is the caller's own, else `owner` names its writer;
    `written` the day a session row of another session was written (`12 Dec`)."""
    if scope == "session":
        if here:
            return "(this session only)"
        return f"(applies to: session of {written})" if written else "(applies to: another session)"
    if scope == "branch":
        shown = label_text(branch, 200)
        return f"(branch {shown} only)" if shown else "(applies to one branch)"
    if scope == "person":
        if owner_is_caller:
            return "(applies to you)"
        shown = label_text(owner, 64)
        return f"(applies to {shown})" if shown else "(applies to one person)"
    return ""


def lead(text: str) -> str:
    """A label as it opens a line's text: the label and one space, or ""."""
    return f"{text} " if text else ""


def text(value: str, stage: str, memory_type: str = "", *, json_text: bool) -> str:
    """A memory's text as a printed line serves it. An undecided decision loses the
    "Proposed" verb a proposed decision record's statement opens with: its label already
    says so. A decided row loses the hedge it was stored with while nobody had decided it
    (`memory_stage.decided_value`). Every other text is unchanged. `json_text` says
    `value` is a stored value's JSON text or a search excerpt of it, whose encoded text is
    served (`served_json`); otherwise `value` is the plain text, served as it is."""
    serve: Callable[[str], str]
    if stage == "undecided" and memory_type == SCHEMA_NAME:
        serve = decision_statement.unproposed
    elif stage == "decided":
        serve = memory_stage.decided_value
    else:
        return value
    return served_json(value, serve) if json_text else serve(value)


_JSON: Final = json.JSONDecoder()


def served_json(stored: str, serve: Callable[[str], str]) -> str:
    """`serve` applied to the text a stored value holds. memory.set stores a string value as
    JSON text, and a search excerpt is that text with ` (#key)` after it (`build_excerpt`):
    the JSON string it opens with is decoded, served, and encoded again only when `serve`
    changed it, the rest kept. An object or a list is unchanged, and any other text (one
    that is no JSON, or a JSON text an excerpt cut short) is served as it is. Only for a
    text that is a stored value or an excerpt of one: plain text opening with a quote
    would be read as JSON."""
    try:
        decoded, end = _JSON.raw_decode(stored) if stored[:1] in ('"', "{", "[") else ("", 0)
    except ValueError:
        decoded, end = "", 0
    if not end:
        return serve(stored)
    if not isinstance(decoded, str):
        return stored
    served = serve(decoded)
    return stored if served == decoded else json.dumps(served) + stored[end:]


def legend(labels: Iterable[str], *, writer_shown: bool = False) -> str:
    """One line explaining the labels in `labels` (the printed ones), or "". Parts are
    joined with "; " in `LEGEND_PARTS` order; the said part names whose session saved a
    line when a labelled line names its writer (`writer_shown`)."""
    shown = [x for x in labels if x]
    parts = [
        sentence + (WRITER_CLAUSE if marker == "said=assistant" and writer_shown else "")
        for marker, sentence in LEGEND_PARTS
        if any(marker in x for x in shown)
    ]
    return f"{'; '.join(parts)}." if parts else ""


_PARTS: Final = frozenset(s for _, s in LEGEND_PARTS) | {SAID_PART + WRITER_CLAUSE}


def legend_once(bodies: Sequence[str]) -> list[str]:
    """`bodies`, the sections of one reply in print order, with each legend part printed
    once: a later section's legend line keeps only the parts no earlier one printed, and a
    legend left with none is dropped. A line is a legend only when every one of its parts
    is a legend sentence, so no memory line is taken for one. Every other line is
    unchanged."""
    said: set[str] = set()
    out: list[str] = []
    for body in bodies:
        lines: list[str] = []
        for line in body.split("\n"):
            parts = line[:-1].split("; ") if line.endswith(".") else []
            if not parts or not all(p in _PARTS for p in parts):
                lines.append(line)
                continue
            fresh = [p for p in parts if p not in said]
            said.update(fresh)
            if fresh:
                lines.append(f"{'; '.join(fresh)}.")
        out.append("\n".join(lines))
    return out
