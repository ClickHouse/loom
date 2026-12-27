"""The embedded parts of an item whose upstream reports their own access, such as a
file's comments, which some readers of the file cannot open. A composer asks `inline`
before it reads a part: the item's text holds the part only where its readers are
exactly the item's. Any other part is cut, read only far enough to know it holds
something, and leaves a placeholder line in its place (`cut`)
(docs/architecture/document-sources.md, Embedded parts). No part is stored as an item of
its own. Pure: no I/O."""

from __future__ import annotations

from server.knowledge.domain.access_list import AccessList, same_readers

# The line a part cut from its item's text leaves in its place: it names no content.
PLACEHOLDER = "[An embedded part with its own access is not shown here.]"
# The id of a Drive file's comments among the parts a copy holds (`source_parts_inline`).
COMMENTS = "comments"


def inline(part: AccessList, item: AccessList) -> bool:
    """Whether a part whose upstream list is `part` stays in the text of an item read under
    `item`: only when both lists admit exactly the same readers, whenever each was read.
    A part with any other list, narrower or wider, is cut."""
    return same_readers(part, item)


def cut(text: str) -> str:
    """`text` with the placeholder of a part cut from it at its end, on a line of its own
    after a blank line, so the text before it keeps its offsets."""
    return f"{text}\n\n{PLACEHOLDER}\n"


__all__ = ["COMMENTS", "PLACEHOLDER", "cut", "inline"]
