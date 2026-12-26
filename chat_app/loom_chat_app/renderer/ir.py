"""The neutral form of a message, and the sealed payload every post takes.

`inventory.document` fills an entry's template into a `Document`. An adapter renders the
document into an unsealed `Payload`, and only `inventory.render` seals that into a
`Rendered`. Building a `Rendered`, `dataclasses.replace` on one included, needs the seal,
and every adapter posting method takes a `Rendered`, so nothing but an inventory entry
can be posted. This module imports nothing from the package, so the inventory imports
the seal from it without a cycle.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import KW_ONLY, InitVar, dataclass
from typing import Any, Final, Literal

# Who sees a post: the conversation, the asker alone, the asker's direct conversation
# with the app, or the app's owner.
Place = Literal["thread", "private", "dm", "owner"]


@dataclass(frozen=True)
class Text:
    """Plain text, shown as written: the adapter never lets the platform parse it."""

    text: str


@dataclass(frozen=True)
class Markdown:
    """Answer text, as Markdown."""

    text: str


@dataclass(frozen=True)
class Context:
    """Small print: sources, a request id."""

    text: str


@dataclass(frozen=True)
class Button:
    """A button whose click comes back as an action event: `action` is its neutral name,
    such as "stop", and `value` what the event carries. Plain text leaves it out."""

    action: str
    text: str
    value: str
    style: str = ""  # "danger" for one that ends something


Node = Text | Markdown | Context | Button


@dataclass(frozen=True)
class Document:
    """An inventory entry with its vars filled in."""

    entry: str
    place: Place
    nodes: tuple[Node, ...]
    vars: Mapping[str, str]


@dataclass(frozen=True)
class Payload:
    """What `Adapter.render` returns. No posting method takes it."""

    body: Mapping[str, Any]  # the platform payload, minus where it goes
    text: str  # the complete plain-text fallback
    omitted: int = 0  # characters left out under the platform's limit


# Imported by `inventory` alone, which is what makes it the one builder of a `Rendered`.
_SEAL: Final = object()


@dataclass(frozen=True)
class Rendered:
    """A payload the inventory sealed: what every adapter posting method takes."""

    entry: str
    place: Place
    body: Mapping[str, Any]
    text: str
    vars: Mapping[str, str]
    omitted: int = 0
    # Nodes of other entries put before the entry's own, such as an answer's delivery
    # header and late-reply line.
    header: tuple[Node, ...] = ()
    _: KW_ONLY
    # Not kept on the instance and without a default, so `dataclasses.replace` refuses a
    # call that does not pass it again.
    _sealed: InitVar[object]

    def __post_init__(self, _sealed: object) -> None:
        if _sealed is not _SEAL:
            raise TypeError("post only inventory payloads")
