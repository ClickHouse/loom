"""The one XML parser the worker's readers build: expat, with every declaration that could
expand or fetch an entity refused where it starts."""

from __future__ import annotations

from collections.abc import Callable
from typing import NoReturn
from xml.parsers import expat

from .sync_types import ReaderError


def _refuse(*_: object) -> NoReturn:
    raise ReaderError("protocol")


def safe_parser(
    start: Callable[[str, dict[str, str]], None],
    end: Callable[[str], None],
    data: Callable[[str], None],
) -> expat.XMLParserType:
    """An expat parser that names each element `<namespace> <local name>`, hands `data`
    each run of text whole, and raises `ReaderError("protocol")` at a document type
    declaration, an entity declaration or an external entity reference, before anything
    the declaration holds is read. So no entity beyond XML's predefined ones is ever
    expanded, and no DTD or external entity is fetched."""
    parser = expat.ParserCreate(namespace_separator=" ")
    parser.buffer_text = True
    parser.StartDoctypeDeclHandler = _refuse
    parser.EntityDeclHandler = _refuse
    parser.UnparsedEntityDeclHandler = _refuse
    parser.ExternalEntityRefHandler = _refuse
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = data
    return parser
