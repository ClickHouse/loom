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

A framework store, session or chat memory reads back its own scope, which holds the rows
its token kept or labelled. A save that drew on per-item content can be kept in another
namespace, or under another user, than the store reads, as the write's answer says
(`withheld.kept_in`); the store does not read such a row back, so it warns of it
(`warn_kept`, `LoomKeptWriteWarning`, which the default warnings filter shows once per
message and call site).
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


class LoomKeptWriteWarning(UserWarning):
    """A store's save was kept in another namespace, or under another user, than the store
    reads, so it does not read the save back."""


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


def kept_elsewhere(
    answer: Mapping[str, Any], namespace: str, user_id: str | None = None
) -> list[Mapping[str, Any]]:
    """The `withheld` of each row a write's answer kept where its writer does not read it
    back: its `withheld.kept_in` names another namespace than `namespace` or, for a writer
    whose reads are scoped to `user_id`, another user. The answer itself for a write of one
    row, each row of its `written` for a write of many."""
    kept: list[Mapping[str, Any]] = []
    for row in (answer, *(answer.get("written") or ())):
        withheld = row.get("withheld") if isinstance(row, Mapping) else None
        if not isinstance(withheld, Mapping):
            continue
        kept_in = withheld.get("kept_in")
        if isinstance(kept_in, Mapping) and (
            kept_in.get("namespace") != namespace
            or (user_id is not None and kept_in.get("user_id") != user_id)
        ):
            kept.append(withheld)
    return kept


def kept_message(writer: str, kept: list[Mapping[str, Any]]) -> str:
    """What `writer` says of the rows its save kept where it does not read them back
    (`kept_elsewhere`): how many, where they are kept and the ways forward the answer
    offers."""
    where = kept[0]["kept_in"]
    ways = dict.fromkeys(
        f"{way['route']} ({way.get('link') or way.get('change')})"
        if way.get("link") or way.get("change")
        else str(way["route"])
        for withheld in kept
        for way in withheld.get("ways_forward") or ()
        if isinstance(way, Mapping) and way.get("route")
    )
    rows = "1 saved row was" if len(kept) == 1 else f"{len(kept)} saved rows were"
    text = (
        f"{writer}: {rows} kept in namespace {where.get('namespace')!r} under user "
        f"{where.get('user_id')!r}, a scope it does not read back"
    )
    return text + (f"; ways forward: {', '.join(ways)}" if ways else "")


def warn_kept(
    writer: object, answer: Mapping[str, Any], namespace: str, user_id: str | None = None
) -> None:
    """Warn when `answer` kept rows of `writer`'s save where it does not read them back:
    outside `namespace` or, for a writer whose reads are scoped to `user_id`, under another
    user (`kept_message`)."""
    kept = kept_elsewhere(answer, namespace, user_id)
    if kept:
        warnings.warn(
            kept_message(type(writer).__name__, kept),
            LoomKeptWriteWarning,
            stacklevel=3,
        )
