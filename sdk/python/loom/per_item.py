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

A framework store, session or chat memory reads back its own scope as an automatic read: a
row there that carries per-item content, one its token kept or labelled, comes back when
the token's per-item check admits its documents, at `True`, and at `"own"` when the token
wrote it. Of the rows other writers drew from per-item documents, a memory recall serves
those the check admits at `True` alone. A save that drew on per-item content can be kept
for the caller's person, filed under that person's user, as the write's answer says
(`withheld.kept_in`). A kept row carries the items it was drawn from, so no read at
`False` serves it. At `"own"` and `True` a `memory.get`, `memory.list` or `memory.bulk_get`
the client makes on its own reads the caller's own kept rows of the namespace back
whatever user it names, and a recall through `memory.search` or `context.pack` under a
named user reads back those kept under that user. The writer warns of each row it does
not read back (`kept_elsewhere`, `warn_kept`, `LoomKeptWriteWarning`): at `False` every
kept row, and at `"own"` and `True` one kept in another namespace, or under another user
than a recall of one user reads. The warning names the first line outside the SDK that led
to the save, the application's or the framework's that called the store, and the default
warnings filter shows it once per message and line. A `SyncAgent` call runs on the agent's
loop thread, whose stack holds no line of the application's, so the thread that waits on
the call raises the call's kept warnings once it returns (`_KeptWarningsHere`).
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import warnings
from collections.abc import Mapping
from contextvars import ContextVar
from types import FrameType, TracebackType
from typing import Any, Final, Literal, TypeAlias

#: What a read the client makes on its own asks of per-item content.
AutomaticPerItem: TypeAlias = bool | Literal["own"]
DEFAULT_AUTOMATIC_PER_ITEM: Final = "own"
#: The request field every content read takes.
FIELD: Final = "include_per_item"
#: The request header that marks a read the client made on its own, and its value.
READ_HEADER: Final = "X-Loom-Read"
AUTOMATIC: Final = "automatic"


# The SDK's files and the event loop's that runs its blocking entry points, which a kept
# warning skips to name the line that led to the save, at whatever depth the save ran.
_INSIDE: Final = tuple(os.path.dirname(f) + os.sep for f in (__file__, asyncio.__file__))
# The messages of the kept warnings a call raises on another thread's event loop, which the
# waiting thread raises (`_KeptWarningsHere`); None where the warning is raised at once.
_HELD: ContextVar[list[str] | None] = ContextVar("loom_held_kept_warnings", default=None)


class LoomPerItemWarning(UserWarning):
    """A reader left out per-item documents the caller may read, because the client's
    `automatic_per_item` is `"own"` or `False`."""


class LoomKeptWriteWarning(UserWarning):
    """A store's save was kept where the store does not read it back: in another namespace,
    or under another user than the store reads."""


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


def kept_elsewhere(
    answer: Mapping[str, Any],
    namespace: str,
    setting: AutomaticPerItem,
    user_id: str | None = None,
) -> list[Mapping[str, Any]]:
    """The `withheld` of each row a write's answer kept where its writer, whose reads send
    `setting` as `automatic_per_item`, does not read it back. At `False` that is every kept
    row: a kept row carries the items it was drawn from, and no read at `False` serves one.
    At `"own"` and `True` it is a row whose `withheld.kept_in` names another namespace than
    `namespace` or, for a writer whose reads are scoped to `user_id`, another user. A writer
    that reads back through `memory.get`, `memory.list` or `memory.bulk_get` passes no user:
    at those settings they serve the token's own kept rows whatever user they name. The
    answer itself for a write of one row, each row of its `written` for a write of many."""
    kept: list[Mapping[str, Any]] = []
    # The `written` of a one-document write says whether it was stored, a flag.
    rows = answer.get("written")
    for row in (answer, *(rows if isinstance(rows, list) else ())):
        withheld = row.get("withheld") if isinstance(row, Mapping) else None
        if not isinstance(withheld, Mapping):
            continue
        kept_in = withheld.get("kept_in")
        if isinstance(kept_in, Mapping) and (
            setting is False
            or kept_in.get("namespace") != namespace
            or (user_id is not None and kept_in.get("user_id") != user_id)
        ):
            kept.append(withheld)
    return kept


def kept_message(writer: str, kept: list[Mapping[str, Any]]) -> str:
    """What `writer` says of the rows its save kept where it does not read them back
    (`kept_elsewhere`): how many, each place they are kept and the ways forward the answer
    offers. `kept` holds at least one row; an empty one raises `ValueError`."""
    if not kept:
        raise ValueError("kept_message needs a row kept_elsewhere returned")
    places = dict.fromkeys(
        f"namespace {where.get('namespace')!r} under user {where.get('user_id')!r}"
        for where in (withheld["kept_in"] for withheld in kept)
    )
    ways = dict.fromkeys(
        f"{way['route']} ({way.get('link') or way.get('change')})"
        if way.get("link") or way.get("change")
        else str(way["route"])
        for withheld in kept
        for way in withheld.get("ways_forward") or ()
        if isinstance(way, Mapping) and way.get("route")
    )
    rows = "1 saved row was" if len(kept) == 1 else f"{len(kept)} saved rows were"
    scopes = "a scope" if len(places) == 1 else "scopes"
    text = f"{writer}: {rows} kept in {' and '.join(places)}, {scopes} it does not read back"
    return text + (f"; ways forward: {', '.join(ways)}" if ways else "")


def warn_kept(
    writer: object,
    answer: Mapping[str, Any],
    namespace: str,
    setting: AutomaticPerItem,
    user_id: str | None = None,
) -> None:
    """Warn when `answer` kept rows of `writer`'s save where it does not read them back at
    `setting`: any at `False`, else outside `namespace` or, for a writer whose reads are
    scoped to `user_id`, under another user (`kept_elsewhere`, `kept_message`). The warning
    names the first line outside the SDK that led to the save; in a call a
    `_KeptWarningsHere` block waits on, the block's thread raises it."""
    kept = kept_elsewhere(answer, namespace, setting, user_id)
    if not kept:
        return
    message = kept_message(type(writer).__name__, kept)
    held = _HELD.get()
    if held is None:
        _warn_kept(message)
    else:
        held.append(message)


def _warn_kept(message: str) -> None:
    """Raise `LoomKeptWriteWarning` with `message` at the first line of this thread's stack
    outside the SDK."""
    level = 1
    frame: FrameType | None = sys._getframe()
    while frame is not None and frame.f_code.co_filename.startswith(_INSIDE):
        level, frame = level + 1, frame.f_back
    warnings.warn(message, LoomKeptWriteWarning, stacklevel=level)


class _KeptWarningsHere:
    """A block that waits on calls another thread's event loop runs in a copy of this
    thread's context, as `SyncAgent` does: the kept warnings those calls raise are held and
    raised in this thread as the block ends, so each names the line that led to the save, not
    the loop thread's. A call the block stops waiting for raises none of its later ones."""

    def __enter__(self) -> None:
        self._held: list[str] = []
        self._token = _HELD.set(self._held)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        _HELD.reset(self._token)
        for message in self._held:
            _warn_kept(message)
