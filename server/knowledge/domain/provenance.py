"""Who wrote a document's text (docs/features/provenance.md): the author kind of a write
and of each of its chunks, and the kinds a writer may declare. Pure: no I/O.

An author kind is '' (unknown), `person`, `bot` or `agent`. A synced item takes the kind
its upstream states of each turn of a chat or meeting, else ''. A direct write takes
`person` for a person's token and `agent` for any other, and a writer may declare its
text machine-written, never a person's.
"""

from __future__ import annotations

import bisect
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import Literal

from server.core.ifc import MACHINE_AUTHOR_KINDS, machine_authored
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.domain.hidden_text import Served

# The kinds a writer may declare of its own text: a downgrade from what Loom decides.
DeclaredAuthorKind = Literal["", "bot", "agent"]
# How a read treats text bots or agents wrote: ranked after the rest, as any other, or
# left out.
MachineAuthored = Literal["demote", "include", "exclude"]
# The refusal of `machine_authored: exclude` on a read of a document at a past time, which
# cuts nothing.
EXCLUDE_PAST_TIME = (
    "knowledge.get leaves out what bots and agents wrote of the document as it is now: send "
    "machine_authored=exclude without revision or known_as_of"
)
# The refusal of `machine_authored: exclude` with `include_turns`: turn ranges count the
# whole text, which the cut shortens.
EXCLUDE_WITH_TURNS = (
    "include_turns serves char ranges in the whole document's text, and "
    "machine_authored=exclude cuts turns from it: read the turns without exclude, where "
    "each names its author_kind"
)


def writer_kind(*, machine_principal: bool, known: bool) -> str:
    """The author kind of a direct write's text: `agent` for a token no person stands
    behind, `person` for a person's, '' when no token names the writer (`known` false)."""
    if not known:
        return ""
    return "agent" if machine_principal else "person"


def declared_kind(declared: str, kind: str) -> str:
    """`kind` unless the writer declares its text machine-written (`bot` or `agent`): a
    writer may only downgrade what Loom decides, never declare a person's text."""
    return declared if declared in MACHINE_AUTHOR_KINDS else kind


def _shared_kind(turns: Iterable[Turn], default: str) -> str:
    """The one kind `turns` state; of more than one, `person` when a person wrote any of
    them, else `bot` (bots and agents, all machine-written); `default` when none states
    one."""
    kinds = {t.author_kind for t in turns} - {""}
    if len(kinds) > 1:
        return "person" if "person" in kinds else "bot"
    return kinds.pop() if kinds else default


def turns_author_kind(turn_map: TurnMap | None) -> str:
    """A chat or meeting document's own kind: the one every turn states, `person` when a
    person wrote any of several kinds, `bot` when only bots and agents did, '' when none
    states one (or there is no turn map)."""
    return _shared_kind(turn_map.turns if turn_map is not None else (), "")


def chunk_author_kinds(
    ranges: Sequence[tuple[int, int]], turn_map: TurnMap | None, document: str
) -> list[str]:
    """Per chunk (`ranges`, each `[char_start, char_end)` in the document's text): the one
    kind every turn it overlaps states, of several `person` when a person wrote any of them
    and `bot` when only bots and agents did, and `document` for a chunk outside every turn,
    one whose turns state none, or every chunk without a turn map."""
    if turn_map is None or not turn_map.turns:
        return [document] * len(ranges)
    return [_shared_kind(turn_map.overlapping(start, end), document) for start, end in ranges]


def machine_turns(turn_map: TurnMap | None, document: str) -> list[tuple[int, int]]:
    """The `[char_start, char_end)` ranges of the turns bots or agents wrote, in order: a
    turn that states no kind takes the document's kind (`document`), as its chunks do
    (`chunk_author_kinds`)."""
    if turn_map is None:
        return []
    return [
        (t.char_start, t.char_end)
        for t in turn_map.turns
        if machine_authored(t.author_kind or document)
    ]


def without_ranges(served: Served, ranges: Sequence[tuple[int, int]]) -> Served:
    """`served` with the stored text's `ranges` (sorted, disjoint) left out as well: each
    range is moved onto the served text past the cuts it already holds, the passages
    inside one are dropped and the rest re-offset, and the cuts name both, merged, in
    the stored text's offsets."""
    if not ranges:
        return served
    starts = [c[0] for c in served.cuts]
    before = [0]  # characters cut before each of `served.cuts`, and in all
    for start, end in served.cuts:
        before.append(before[-1] + end - start)

    def at(x: int) -> int:  # a stored offset's place in the served text
        i = bisect.bisect_right(starts, x) - 1
        if i >= 0 and x < served.cuts[i][1]:
            return served.cuts[i][0] - before[i]
        return x - before[i + 1]

    out: list[str] = []
    pos = 0
    gone: list[tuple[int, int]] = []
    for start, end in ranges:
        a, b = max(at(start), pos), at(end)
        if b > a:
            out.append(served.text[pos:a])
            gone.append((a, b))
            pos = b
    out.append(served.text[pos:])
    kept = []
    for p in served.passages:
        shift = 0
        for a, b in gone:
            if p.start < b and p.end > a:
                break
            if b <= p.start:
                shift += b - a
        else:
            kept.append(replace(p, start=p.start - shift, end=p.end - shift))
    merged: list[tuple[int, int]] = []
    for start, end in sorted((*served.cuts, *ranges)):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return replace(served, text="".join(out), passages=tuple(kept), cuts=tuple(merged))


__all__ = [
    "EXCLUDE_PAST_TIME",
    "EXCLUDE_WITH_TURNS",
    "DeclaredAuthorKind",
    "MachineAuthored",
    "chunk_author_kinds",
    "declared_kind",
    "machine_turns",
    "turns_author_kind",
    "without_ranges",
    "writer_kind",
]
