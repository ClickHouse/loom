"""Per-item content in the reads a client makes on its own.

A per-item document is one Loom serves through its own access list, as each copy of a
source whose items say who may open them; a per-item row is a memory drawn from such a
document, or kept in one person's own scope because it drew on one. A read the client
makes on its own, not at a model's or a person's choice (a framework's recall callback, a
retriever), goes through `Agent.automatic_read`: it sends `include_per_item` with the
client's `automatic_per_item` and the header `X-Loom-Read: automatic`. `"own"`, the
default, serves no per-item document and only the per-item rows the caller's principal
wrote; `False` serves none; `True` serves every one the caller's per-item check admits,
within each collection's `recall_per_item` limit.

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


def left_out(answer: Mapping[str, Any]) -> int:
    """How many per-item documents and rows the caller may read the answer left out by the
    request's own `include_per_item`: its `include_per_item` entry's count, 0 when it has
    none, when the count failed, or when a collection limit left them out (`clamped`)."""
    for entry in answer.get("applied") or ():
        if isinstance(entry, Mapping) and entry.get("field") == FIELD:
            count = entry.get("left_out")
            if entry.get("reason") != "left_out" or isinstance(count, bool):
                return 0
            return max(count, 0) if isinstance(count, int) else 0
    return 0


# The reader classes that warned in this process.
_WARNED: set[type] = set()
_WARNED_LOCK = threading.Lock()


def warn_left_out(reader: object, answer: Mapping[str, Any]) -> None:
    """Warn, once per process for each reader class, that `answer` left out per-item
    documents the caller may read (`left_out`), naming the count and the client setting
    that reads them. The warning names the reader's own line: a reader a framework calls
    sits at no fixed depth below the application, so a filter matches the category."""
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
        "may read: set automatic_per_item=True (on the client, or on Haystack's "
        "LoomDocumentStore) to read the documents served through their own access lists, "
        "within each collection's limit",
        LoomPerItemWarning,
        stacklevel=2,
    )
