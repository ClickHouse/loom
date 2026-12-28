"""An email thread sent as one record the server composes (`shape: email_thread`).

A mapped reader builds the record from its spec's `thread` paths, a table reader from a
row whose body column holds the thread's messages. The engine sends it under MEDIA_TYPE
only to a server whose claim answer lists FEATURE among its `server_features`, and counts
it `withheld_n1` otherwise. Nor does it send a thread from a mailbox the claim names
withheld: it counts that one MAILBOX_REFUSED, as a put the server refuses for its mailbox
is. A table reader asks no directory about a mailbox, so its turn reports each one the
claim names with no type and no credential reach (`unreported`). The worker composes
nothing: the server's mail composer writes the text, a turn per message. Of a message's
headers only those that mark automated mail leave the worker, the ones the composer
reads. The record's format:
docs/guides/document-worker-as-a-service.md#shapes.
"""

from __future__ import annotations

from typing import Any, Final, Literal

from ._syntax import canonical

MEDIA_TYPE: Final = "application/vnd.loom.email-thread+json"
# The word of a claim answer's `server_features` that says the server composes a record.
FEATURE: Final = "email_thread_put"
# The put status, and the count, of a thread whose mailbox the source's guard does not
# admit: nothing of it is stored.
MAILBOX_REFUSED: Final = "mailbox_refused"
# The headers that mark automated mail, by lower-cased name: the server's mail composer
# reads these alone.
AUTOMATED_HEADERS: Final = ("auto-submitted", "precedence", "x-autoreply", "x-autorespond")
Shape = Literal["email_thread"]


def kept_headers(headers: Any) -> dict[str, str]:
    """Of a message's headers, an object of names to values or a list of `{"name",
    "value"}` objects, those that mark automated mail, by lower-cased name: the only ones
    the server reads, so no other leaves the worker. A value that is no string is none."""
    if isinstance(headers, dict):
        pairs = list(headers.items())
    elif isinstance(headers, list):
        pairs = [(h.get("name"), h.get("value")) for h in headers if isinstance(h, dict)]
    else:
        return {}
    return {
        name.strip().lower(): value
        for name, value in pairs
        if isinstance(name, str)
        and isinstance(value, str)
        and name.strip().lower() in AUTOMATED_HEADERS
    }


def person(name: str, email: str) -> dict[str, Any]:
    """A sender or a visible recipient, as the record names them."""
    return {"name": name, "email": email}


def record(mailbox: str, conversation_id: str, messages: list[Any]) -> dict[str, Any]:
    """The record of a thread read from `mailbox`, its address lower-cased as the source
    names its mailboxes."""
    return {
        "mailbox": mailbox.strip().lower(),
        "conversation_id": conversation_id,
        "messages": messages,
    }


def text_of(record: dict[str, Any]) -> str:
    """The record as the put's text: its one JSON spelling, so a thread that did not
    change is sent with the same SHA-256. ValueError for a number JSON cannot spell."""
    return canonical(record).decode()


def unreported(mailboxes: Any) -> list[dict[str, str]] | None:
    """The mailbox evidence of a reader with no directory to ask, a table profile's: each
    mailbox a claim answer's `mailboxes` names, with neither a type nor a credential's
    reach, so the source's guard admits one only on a person admin's attestation and
    acknowledgement. None when the answer names none."""
    if not isinstance(mailboxes, list):
        return None
    return [
        {"address": one["address"]}
        for one in mailboxes
        if isinstance(one, dict) and isinstance(one.get("address"), str)
    ]


def admitted(mailboxes: Any) -> frozenset[str] | None:
    """The mailboxes a claim answer's `mailboxes` names admitted, those it withholds for
    no rule; None when the answer names none, as a source that is no mail source."""
    if not isinstance(mailboxes, list):
        return None
    return frozenset(
        one["address"]
        for one in mailboxes
        if isinstance(one, dict) and isinstance(one.get("address"), str) and not one.get("withheld")
    )


__all__ = [
    "AUTOMATED_HEADERS",
    "FEATURE",
    "MAILBOX_REFUSED",
    "MEDIA_TYPE",
    "Shape",
    "admitted",
    "kept_headers",
    "person",
    "record",
    "text_of",
    "unreported",
]
