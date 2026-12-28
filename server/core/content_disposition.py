"""The `Content-Disposition` header of a file a response carries."""

from __future__ import annotations


def content_disposition(kind: str, filename: str) -> str:
    """`kind` (`inline` or `attachment`) and the file's name, reduced to printable ASCII
    without quotes or backslashes: no name breaks out of the header or fails the header's
    latin-1 encoding."""
    safe = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in filename)
    return f'{kind}; filename="{safe}"'
