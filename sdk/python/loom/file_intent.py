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
