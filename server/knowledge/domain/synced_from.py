"""The line the combined search tool prints under a hit of an imported copy
(`synced_from`): an assigned source's upload or an MCP worker copy. Pure: no I/O."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from server.core.datetimes import ago, as_aware_utc

# A name or an id on the line, at most; the structured hit carries it whole.
_SHOWN_CHARS = 200  # not a setting: the width of one value in the tool's text


def _one_line(value: Any) -> str:
    """A stored value on one line: the host chose it, so it starts no line of its own."""
    return " ".join(str(value or "").split())


def _cut(text: str) -> str:
    return text if len(text) <= _SHOWN_CHARS else text[:_SHOWN_CHARS] + "…"


def _checked(synced_at: Any, now: datetime) -> str:
    try:
        at = as_aware_utc(datetime.fromisoformat(str(synced_at))) if synced_at else None
    except ValueError:
        at = None
    if at is None:
        return "last check unknown"
    return f"checked {ago(max(0, int((now - at).total_seconds())))}"


def imported_line(synced: Mapping[str, Any], now: datetime) -> str:
    """`imported from <name>, checked <age>; current document: <link> (id <id>)`: the
    copy's source, how old the copy's text is at most (`synced_at`: an assigned source's
    last verified turn, an MCP worker copy's last read that matched its text), and where
    the current document is read (the id alone when the copy has no link)."""
    link = _one_line(synced.get("link"))
    document_id = _cut(_one_line(synced.get("document_id")))
    current = f"{link} (id {document_id})" if link else f"id {document_id}"
    return (
        f"imported from {_cut(_one_line(synced.get('name')))}, "
        f"{_checked(synced.get('synced_at'), now)}; current document: {current}"
    )


__all__ = ["imported_line"]
