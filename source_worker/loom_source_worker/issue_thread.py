"""An issue thread sent as one record the server composes (`shape: issue_thread`).

A mapped reader builds the record from its spec's `thread` paths, a table reader from a
row's columns. The engine sends it under MEDIA_TYPE only to a server whose claim answer
lists FEATURE among its `server_features`, and counts it `withheld_n1` otherwise. The
worker composes nothing: the server's issue composer writes the text, a turn per comment
and per field change, so the text never depends on the worker's release. The worker only
drops the changes of fields the spec does not name, before the record leaves it. The
record's format: docs/guides/document-worker-as-a-service.md#shapes.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import Annotated, Any, Final, Literal

from pydantic import StringConstraints

from ._syntax import canonical, put_link

MEDIA_TYPE: Final = "application/vnd.loom.issue-thread+json"
# The word of a claim answer's `server_features` that says the server composes a record.
FEATURE: Final = "issue_thread_put"
# The put status of a record the server's format refuses: its document fails under it.
INVALID_FORMAT: Final = "invalid_format"
# The put's bound on a link, in characters: the server's format refuses a record with a
# longer one, so a reader sends such a link as none.
MAX_LINK_CHARS: Final = 2048
# The fields whose changes a record carries when the spec names none.
DEFAULT_EVENT_FIELDS: Final = ("status", "resolution", "assignee")
# The most fields a spec names, and the longest name.
EVENT_FIELDS_MAX: Final = 32
Shape = Literal["issue_thread"]
EventField = Annotated[str, StringConstraints(min_length=1, max_length=64)]


def person(name: str, email: str, non_human: bool) -> dict[str, Any]:
    """Who wrote an issue, a comment or a change, as the record names them."""
    return {"name": name, "email": email, "non_human": non_human}


def record_link(link: str) -> str:
    """`link` when a record may carry it: one a copy may store (`put_link`), of at most
    MAX_LINK_CHARS characters; else '', as the server's format refuses the whole record
    over any other."""
    return put_link(link) if len(link) <= MAX_LINK_CHARS else ""


def kept_events(events: Iterable[dict[str, Any]], fields: Collection[str]) -> list[dict[str, Any]]:
    """The changes of `events` to one of `fields`, in their order."""
    return [e for e in events if e.get("field") in fields]


def text_of(record: dict[str, Any]) -> str:
    """The record as the put's text: its one JSON spelling, so a thread that did not
    change is sent with the same SHA-256. ValueError for a number JSON cannot spell."""
    return canonical(record).decode()


__all__ = [
    "DEFAULT_EVENT_FIELDS",
    "EVENT_FIELDS_MAX",
    "FEATURE",
    "INVALID_FORMAT",
    "MAX_LINK_CHARS",
    "MEDIA_TYPE",
    "EventField",
    "Shape",
    "kept_events",
    "person",
    "record_link",
    "text_of",
]
