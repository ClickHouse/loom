"""The embedded parts of an item whose upstream reports their own access, such as a
file's comments, which some readers of the file cannot open. A composer gives an item's
text as segments in order, each embedded block marked as a `Part` with the list its
upstream reports for it, and `split_parts` decides what the item's own text may hold:
only what every reader of the item's list may read (docs/architecture/document-sources.md,
Embedded parts). A cut part is left out; no part is stored as an item of its own. Pure: no
I/O."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from server.knowledge.domain.access_list import AccessList, same_readers

# The line a part cut from its item's text leaves in its place: it names no content.
PLACEHOLDER = "[An embedded part with its own access is not shown here.]"


@dataclass(frozen=True, slots=True)
class Part:
    """An embedded block of an item's text and the list its upstream reports for it."""

    part_id: str
    text: str
    access: AccessList


@dataclass(frozen=True, slots=True)
class Split:
    """An item's text with its parts placed: the ids of the parts it holds (`inline`), and
    how many it leaves out, each in place of a placeholder."""

    text: str
    inline: tuple[str, ...] = ()
    left_out: int = 0


def split_parts(segments: Iterable[str | Part], parent: AccessList) -> Split:
    """The item's text from `segments`, its plain text and its parts in order, for an item
    read under `parent`. A part whose list admits exactly the parent's readers stays
    inline; one with any other list, narrower or wider, is cut, leaving the placeholder on
    a line of its own after a blank line, so the text before it keeps its offsets. A part
    with no text holds nothing to place."""
    text: list[str] = []
    inline: list[str] = []
    left_out = 0
    for segment in segments:
        if isinstance(segment, str):
            text.append(segment)
        elif not segment.text:
            continue
        elif same_readers(segment.access, parent):
            text.append(segment.text)
            inline.append(segment.part_id)
        else:
            text.append(f"\n\n{PLACEHOLDER}\n")
            left_out += 1
    return Split("".join(text), tuple(inline), left_out)


__all__ = ["PLACEHOLDER", "Part", "Split", "split_parts"]
