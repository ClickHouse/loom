"""The neutral form of a message, and the sealed payload every post takes.

`inventory.document` fills an entry's template into a `Document`. An adapter renders the
document into an unsealed `Payload`, and only `inventory.render` seals that into a
`Rendered`. Every adapter posting method takes a `Rendered`, so nothing but an inventory
entry can be posted. This module imports nothing from the package, so the inventory
imports the seal from it without a cycle.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Literal

# Who sees a post: the conversation, the asker alone, the asker's direct conversation
# with the app, or the app's owner.
Place = Literal["thread", "private", "dm", "owner"]


@dataclass(frozen=True)
class Text:
    """Plain text; the adapter escapes it."""

    text: str


@dataclass(frozen=True)
class Markdown:
    """Answer text, as Markdown."""

    text: str


@dataclass(frozen=True)
class Context:
    """Small print: sources, a request id."""

    text: str


Node = Text | Markdown | Context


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
    _sealed: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._sealed is not _SEAL:
            raise TypeError("post only inventory payloads")
