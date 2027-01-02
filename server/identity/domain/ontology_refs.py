"""The pure rules of a vocabulary entry's code refs as the follow sees them: whether a
change is material (`material_change`), what kind it is, what readers are told
(`shown_state`), and how stale refs group per entry for the worklist
(docs/architecture/team-vocabulary.md#the-quiet-change-rule).

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.code.domain.anchor import Definition, bare_name
from server.code.domain.declaration import has_grammar
from server.code.domain.symbol_prints import Prints, clean, clean_lines, direct_children
from server.identity.domain.code_refs import split_stored

# The constant print of a file ref: a file ref follows its file's place, never its text.
FILE_REF_PRINT: Final = "file"
# The index's kinds of a leaf whose text is what a term says of it: a data definition (a
# SQL table or view, a Prisma or dbt model, a type alias) and a Markdown section, which
# spans its subsections. A proto message, a Thrift struct and a GraphQL type are indexed
# as `struct`, a container (declaration.CONTAINER_KINDS).
TEXT_LEAF_KINDS: Final = frozenset({"table", "view", "model", "type", "section"})
# The display states that flag an entry as possibly stale, worst first.
STALE_SHOWN: Final = ("missing", "changed", "renamed")
# The worklist state of an entry whose stale refs all lie in repositories its reader
# cannot read.
STALE_HIDDEN: Final = "stale_hidden"
# not a setting: what a reviewer reads of a container's members, a table's columns or a
# section's lines. A ref row keeps the list it was written with, so a list read under
# another bound, or a line under another cut (`MEMBER_CHARS`), would differ from it where
# the code does not
MEMBERS_MAX: Final = 30
MEMBER_CHARS: Final = 120

_SHOWN: Final = {
    "fresh": "current",
    "changed": "changed",
    "missing": "missing",
    "unresolved": "unresolved",
    "pending": "pending",
}


def material_change(symbol_kind: str, def_kind: str, base: Prints, now: Prints) -> bool:
    """Whether a definition the follow found changed changed in a way that can make the
    entry's text wrong. A change of comments, where the language has a comment syntax,
    or of docstrings (a class's or function's first statement, any string statement of a
    Python class, such as an attribute docstring) alone is never material, but a
    directive comment (Go's `//go:` and `//export`, Python's `# type:`) is code. A
    container changed when its head, its own statements or its direct members' names and
    heads did, not when only comments, its docstrings or a member's body did, alone or
    together; a parsed container that declares no member has no own print, so an edit of
    its own statements alone is the exception and reads quiet. A data leaf (a table's
    columns, a model's fields) and a Markdown section changed with their text; any other
    leaf only with its head. A file ref never changes: its print is constant."""
    if def_kind == "file" or base.doc_blind == now.doc_blind:
        return False
    if def_kind == "container":
        return base.sig != now.sig or base.own != now.own or base.members_sig != now.members_sig
    if symbol_kind in TEXT_LEAF_KINDS:
        return True
    return base.sig != now.sig


def change_kind(symbol_kind: str, base: Prints, now: Prints) -> str:
    """The kind of a material change: its head, else a table's or view's columns, else a
    container's members, a data leaf's fields or a section's lines. A method body edit is
    never material, so no "body" is answered."""
    if base.sig != now.sig:
        return "signature"
    return "columns" if symbol_kind in ("table", "view") else "members"


def settled_state(
    symbol_kind: str, def_kind: str, base: Prints, now: Prints, *, at_anchored_place: bool
) -> str:
    """The follow state of a row printed again under new rules: changed when the change
    is material under them, else fresh at its anchored place or moved."""
    if material_change(symbol_kind, def_kind, base, now):
        return "changed"
    return "fresh" if at_anchored_place else "moved"


def shown_state(state: str, *, qualified_name: str, anchored_name: str) -> str:
    """What readers are told of a follow state: a move under the same bare name is
    current (the code only moved file), one under another name renamed."""
    if state == "moved":
        same = bare_name(qualified_name) == bare_name(anchored_name)
        return "current" if same else "renamed"
    return _SHOWN.get(state, "unresolved")


def carried_since(old_shown: str, new_shown: str, old_since: datetime, at: datetime) -> datetime:
    """When the display state took its value: kept while it stays, `at` when it moves."""
    return old_since if old_shown == new_shown else at


def worst(states: Iterable[str]) -> str:
    """The worst stale state among `states` (missing, then changed, then renamed); '' when
    none is stale."""
    found = set(states)
    return next((s for s in STALE_SHOWN if s in found), "")


@dataclass(frozen=True, slots=True)
class Stale:
    """One possibly stale entry as a reader sees it: the worst state of its stale refs in
    repositories the reader reads, and since when the oldest of those has been flagged;
    `STALE_HIDDEN` and no time when every stale ref lies in another repository."""

    worst: str
    since: datetime | None


def by_entry(
    rows: Iterable[Mapping[str, Any]], readable: Collection[str]
) -> dict[tuple[str, str], Stale]:
    """Stale ref rows grouped by entry (kind, name), the worklist's grouping, as a reader
    of the repositories `readable` (ids) sees them: a stale ref in another repository
    tells only that the entry has one, never its state or time."""
    shown: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for r in rows:
        if r["shown_state"] not in STALE_SHOWN:
            continue
        refs = shown.setdefault((str(r["kind"]), str(r["name"])), [])
        if split_stored(str(r["declared"]))[0] in readable:
            refs.append(r)
    return {
        key: Stale(worst(r["shown_state"] for r in refs), min(r["state_since"] for r in refs))
        if refs
        else Stale(STALE_HIDDEN, None)
        for key, refs in shown.items()
    }


def direct_members(
    d: Definition, defs: Sequence[Definition], lines: Sequence[str], language: str
) -> list[str]:
    """The line naming each direct member of `d` (a container's members, a table's
    columns, a model's fields), stripped, each cut at MEMBER_CHARS, at most MEMBERS_MAX,
    in source order: what a reviewer compares when the members changed and the head did
    not. Where the path's language has a grammar, every member tree-sitter finds
    (`Definition.member_lines`, fields included); else the first line of each definition
    directly inside `d`, or, for one with none (a proto message, a Prisma model), the
    lines of its own text without comments."""
    if has_grammar(d.path):
        found = list(d.member_lines)
    elif children := direct_children(d, defs):
        found = [clean(lines[c.start_line - 1], language) for c in children]
    else:
        # the lines after its head, comments removed from its whole text (a block comment
        # spans lines); a closing brace names nothing and is dropped below
        found = clean_lines("\n".join(lines[d.start_line - 1 : d.end_line]), language)[1:]
    shown = [line.strip()[:MEMBER_CHARS] for line in found]
    return [line for line in shown if any(ch.isalnum() for ch in line)][:MEMBERS_MAX]


def section_lines(d: Definition, lines: Sequence[str], language: str) -> list[str]:
    """A Markdown section's lines after its heading, its subsections' included, as a
    reviewer compares them: whitespace folded, blank lines left out, and a line longer
    than MEMBER_CHARS in pieces of that length, so an edit past the cut is in a piece."""
    out: list[str] = []
    for line in clean_lines("\n".join(lines[d.start_line : d.end_line]), language):
        out += [line[i : i + MEMBER_CHARS] for i in range(0, len(line), MEMBER_CHARS)]
    return out


def around_change(before: Sequence[str], now: Sequence[str]) -> tuple[list[str], list[str]]:
    """`before` and `now` from the line before their first difference through the line
    after their last, at most MEMBERS_MAX each: a section's lines can run far past
    MEMBERS_MAX, and what a reviewer reads of them must hold what changed."""
    first, shortest = 0, min(len(before), len(now))
    while first < shortest and before[first] == now[first]:
        first += 1
    last = 0  # the lines equal at the end, after the first difference
    while last < shortest - first and before[-1 - last] == now[-1 - last]:
        last += 1
    start = max(first - 1, 0)
    return (
        list(before[start : len(before) - last + 1][:MEMBERS_MAX]),
        list(now[start : len(now) - last + 1][:MEMBERS_MAX]),
    )


def stale_phrase(shown: str, change_kind: str, name: str, *, confirmed: bool) -> str:
    """What an agent is told of a stale ref of the entry `name`: its signature changed,
    it changed, or it was removed, since the entry was accepted or, for a ref a confirm
    re-baselined, last confirmed; '' for any other state (a rename shows the new place
    and needs no marker)."""
    when = "this was last confirmed" if confirmed else "this was accepted"
    if shown == "missing":
        return f"{name} was removed since {when}"
    if shown != "changed":
        return ""
    if change_kind == "signature":
        return f"{name}'s signature changed since {when}"
    return f"{name} changed since {when}"
