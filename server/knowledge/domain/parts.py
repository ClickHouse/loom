"""The embedded parts of an item whose upstream reports their own access, such as a
file's comments, which some readers of the file cannot open. A composer gives an item's
text as segments in order, each embedded block marked as a `Part` with the list its
upstream reports for it, and `split_parts` decides what the item's own text may hold:
only what every reader of the item's list may read (docs/architecture/document-sources.md,
Embedded parts). Pure: no I/O."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from server.knowledge.domain.access_list import AccessList, same_readers

# The line a part cut from its item's text leaves in its place: it names no content.
PLACEHOLDER = "[An embedded part with its own access is not shown here.]"


@dataclass(frozen=True, slots=True)
class Part:
    """An embedded block of an item's text: `access` is the list its upstream reports for
    it, None when the upstream reports none."""

    part_id: str
    text: str
    access: AccessList | None


@dataclass(frozen=True, slots=True)
class Split:
    """An item's text with its parts placed: `text` holds each part whose list admits the
    item's readers exactly and a placeholder for every other; `parts` are those with a
    list of their own, each its own item or left out by a writer that stores none, and
    `without_list` counts those left out because their upstream reports no list."""

    text: str
    parts: tuple[Part, ...] = ()
    without_list: int = 0

    @property
    def left_out(self) -> int:
        """The parts the item's text does not hold."""
        return len(self.parts) + self.without_list


def split_parts(segments: Iterable[str | Part], parent: AccessList) -> Split:
    """The item's text from `segments`, its plain text and its parts in order, for an item
    read under `parent`. A part whose list admits exactly the parent's readers stays
    inline; one with any other list, narrower or wider, is cut, and so is one with no list,
    each leaving the placeholder on a line of its own after a blank line, so the text
    before it keeps its offsets. A part with no text holds nothing to place."""
    text: list[str] = []
    own: list[Part] = []
    without_list = 0
    for segment in segments:
        if isinstance(segment, str):
            text.append(segment)
        elif not segment.text:
            continue
        elif segment.access is not None and same_readers(segment.access, parent):
            text.append(segment.text)
        else:
            text.append(f"\n\n{PLACEHOLDER}\n")
            if segment.access is None:
                without_list += 1
            else:
                own.append(segment)
    return Split("".join(text), tuple(own), without_list)


__all__ = ["PLACEHOLDER", "Part", "Split", "split_parts"]
