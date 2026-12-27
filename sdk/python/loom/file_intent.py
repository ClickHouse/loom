"""Separate a reported condition from a single request for a source location."""

from __future__ import annotations

import re
from typing import NamedTuple

_REQUEST = re.compile(r"\b(?:where|which|what|why|how|who)\b", re.I)
_LOCATION = re.compile(
    r"(?:where|(?:which|what) (?:function|method|check|rule|code|line|(?:java )?(?:file|class))) ",
    re.I,
)


class LocationRequest(NamedTuple):
    report: str
    action: str


def location_request(query: str) -> LocationRequest | None:
    """Leave all modifiers and literals for the operation that can check them."""
    if len(query) > 256 or not query.isascii() or not query.isprintable():
        return None
    text = query[:-1] if query.endswith(("?", ".")) else query
    if "?" in text:
        return None
    starts = [m.start() for m in _REQUEST.finditer(text)]
    if len(starts) != 1:
        return None
    offset = starts[0]
    if offset and text[offset - 1] != " ":
        return None
    action = text[offset:]
    if not _LOCATION.match(action):
        return None
    report = text[:offset].rstrip()
    if report.endswith((",", ".")):
        report = report[:-1]
    return LocationRequest(report, action)


_PREFACE = re.compile(
    r"^(?:(?:can|could|would|will) you (?:please )?|please |"
    r"i(?:'m| am) (?:trying|looking) to |i(?:'d| would) like to )",
    re.I,
)


_COMMAND = re.compile(
    r"(?:find|locate|identify|show|point|trace|follow|walk|tell|explain|describe|give) ",
    re.ASCII | re.I,
)


def command_text(query: str) -> str:
    """Drop one request preface before an explicit command, keeping its arguments intact."""
    if len(query) > 256 or not query.isprintable():
        return query
    # The apostrophe in a contraction can be typographic. Never fold an identifier.
    normalized = query.replace("’", "'")
    if not normalized.isascii():
        return query
    opening = _PREFACE.match(normalized)
    if opening and _COMMAND.match(query, opening.end()):
        return query[opening.end() :]
    return query


class Sentence(NamedTuple):
    """Retain spelling and word order, including the object of a negation."""

    text: str
    asked: bool
    words: tuple[str, ...]

    @property
    def lower(self) -> str:
        return self.text.lower()

    @property
    def action(self) -> str:
        """Remove an optional request preface. Keep exclusions and modifiers."""
        return _PREFACE.sub("", self.text, count=1)

    def has(self, *alternatives: str) -> bool:
        """Test for a whole word, without changing the spelling used for binding."""
        return any(word.lower() in alternatives for word in self.words)


def sentences(query: str) -> tuple[Sentence, ...]:
    """Split a bounded report and its requests without breaking code or decimals."""
    if len(query) > 256:
        return ()
    text = query.replace("’", "'").strip(" ")
    if not text or not text.isascii() or not text.isprintable():
        return ()
    pieces = re.split(r"(?<=[?.]) +", text)
    if len(pieces) > 3:
        return ()
    result = []
    for part in pieces:
        asked = part.endswith("?")
        prose = part[:-1] if part.endswith(("?", ".")) else part
        if not prose or "?" in prose or prose.endswith("."):
            return ()
        words = tuple(re.findall(r"\w+(?:['-]\w+)*", prose))
        if not words:
            return ()
        result.append(Sentence(prose, asked, words))
    return tuple(result)
