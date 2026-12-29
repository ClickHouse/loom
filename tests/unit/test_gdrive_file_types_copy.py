"""The dashboard's copy of a Drive source's file kinds (frontend/src/lib/knowledgeSources.ts)
is the server's: `FILE_TYPES` offers every kind a config's `include` takes, in the order a
stored `include` keeps them, which is the list All file types writes, and
`DEFAULT_INCLUDE` holds the kinds a config without `include` takes."""

from __future__ import annotations

import json
import re
from pathlib import Path

from server.knowledge.domain.sources import (
    GDRIVE_DEFAULT_INCLUDE,
    GDRIVE_MEDIA_KINDS,
    GDRIVE_MIME_TYPES,
)

TS = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "knowledgeSources.ts"


def _declared(pattern: str) -> str:
    """The text the dashboard's declaration matching `pattern` holds."""
    found = re.search(pattern, TS.read_text(), re.S)
    assert found is not None, pattern
    return found[1]


def test_the_dashboard_offers_every_drive_kind_in_the_server_s_order() -> None:
    body = _declared(r"export const FILE_TYPES: readonly FileType\[\] = \[(.*?)\n\];")
    # `parse_include`'s order: the document kinds, then the media kinds.
    assert tuple(re.findall(r'value: "(\w+)"', body)) == (*GDRIVE_MIME_TYPES, *GDRIVE_MEDIA_KINDS)


def test_the_dashboard_s_default_drive_kinds_are_the_server_s() -> None:
    body = _declared(r"export const DEFAULT_INCLUDE = (\[.*?\]) as const;")
    assert tuple(json.loads(body)) == GDRIVE_DEFAULT_INCLUDE
