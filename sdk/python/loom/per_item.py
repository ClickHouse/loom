"""Per-item content in the reads a client makes on its own.

A per-item document is one Loom serves through its own access list, as each copy of a
source whose items say who may open them. A read the client makes on its own, not at a
model's or a person's choice (a framework's recall callback, a retriever), goes through
`Agent.automatic_read`: it sends `include_per_item` with the client's `automatic_per_item`
and the header `X-Loom-Read: automatic`. At `"own"`, the default, and at `False` a
document search serves no per-item document; at `True` it serves every one the caller's
per-item check admits, within each collection's `recall_per_item` limit. What each value
asks of other reads is in docs/architecture/access-lists.md ("Which reads serve per-item
content").

A reader of documents whose answer left out per-item documents the caller may read says
so once per process (`warn_left_out`, `LoomPerItemWarning`).
"""

from __future__ import annotations

import threading
import warnings
from collections.abc import Mapping
from typing import Any, Final, Literal, TypeAlias

#: What a read the client makes on its own asks of per-item content.
AutomaticPerItem: TypeAlias = bool | Literal["own"]
DEFAULT_AUTOMATIC_PER_ITEM: Final = "own"
#: The request field every content read takes.
FIELD: Final = "include_per_item"
#: The request header that marks a read the client made on its own, and its value.
READ_HEADER: Final = "X-Loom-Read"
AUTOMATIC: Final = "automatic"


class LoomPerItemWarning(UserWarning):
    """A reader left out per-item documents the caller may read, because the client's
    `automatic_per_item` is `"own"` or `False`."""


def as_setting(value: object) -> AutomaticPerItem | None:
    """`value` as a setting of `automatic_per_item`, or None when it is not one."""
    if value is True or value is False:
        return value
    return DEFAULT_AUTOMATIC_PER_ITEM if value == DEFAULT_AUTOMATIC_PER_ITEM else None


def _entry(answer: Mapping[str, Any]) -> Mapping[str, Any]:
    """The answer's `include_per_item` entry, empty when it has none."""
    for entry in answer.get("applied") or ():
        if isinstance(entry, Mapping) and entry.get("field") == FIELD:
            return entry
    return {}


def left_out(answer: Mapping[str, Any]) -> int:
    """What the answer's `include_per_item` entry counts as left out by the request's own
    `include_per_item` that the caller may read: 0 when it has no such entry, when the
    count failed, or when a collection limit left the content out (`clamped`)."""
    entry = _entry(answer)
    count = entry.get("left_out")
    if entry.get("reason") != "left_out" or isinstance(count, bool):
        return 0
    return max(count, 0) if isinstance(count, int) else 0


def clamped(answer: Mapping[str, Any]) -> str | None:
    """The collection limit, `recall_per_item` or `bulk_per_item`, that the answer's
    `include_per_item` entry names as having left per-item content out, or None."""
    entry = _entry(answer)
    setting = entry.get("setting")
    if entry.get("reason") != "clamped" or not isinstance(setting, str):
        return None
    return setting or None


# The reader classes that warned in this process.
_WARNED: set[type] = set()
_WARNED_LOCK = threading.Lock()


def warn_left_out(
    reader: object, answer: Mapping[str, Any], *, setting_on: str = "the client"
) -> None:
    """Warn, once per process for each reader class, that `answer` left out per-item
    documents the caller may read (`left_out`), naming the count and the setting that reads
    them, on `setting_on`: where the reader's `automatic_per_item` is set. The warning
    names the reader's own line: a reader a framework calls sits at no fixed depth below
    the application, so a filter matches the category."""
    count = left_out(answer)
    if not count:
        return
    kind = type(reader)
    with _WARNED_LOCK:
        if kind in _WARNED:
            return
        _WARNED.add(kind)
    warnings.warn(
        f"{kind.__name__} left out {count} {'document' if count == 1 else 'documents'} you "
        f"may read: set automatic_per_item=True on {setting_on} to read the documents "
        "served through their own access lists, within each collection's limit",
        LoomPerItemWarning,
        stacklevel=2,
    )
