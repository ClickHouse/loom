"""The marker a repository's instruction file carries for a memory, and which files count.

A line Loom writes into `AGENTS.md` or `CLAUDE.md` ends with `<!-- loom:<12 hex>.<8 hex> -->`:
the first 12 hex digits of the memory's id (dashes removed) and the first 8 of its
`content_sha256`. Written as text, the marker is `loom:3f2a9c1e7b4d.9e1c22ab`. Pure
functions, no I/O.
"""

from __future__ import annotations

import re

# The memory id of a namespace's watermark row in loom.memory_instruction_refs.
NIL_ID = "00000000-0000-0000-0000-000000000000"

# A file Claude Code or Codex loads from the repository by itself.
_LOADED = re.compile(
    r"^(?:(?:[^/]+/)*(?:AGENTS|CLAUDE|AGENTS\.override)\.md|\.claude/rules/.+\.md)$"
)


def id12(memory_id: str) -> str:
    """The 12 hex digits a marker names a memory by."""
    return memory_id.replace("-", "").lower()[:12]


def uuid_prefix(id12_: str) -> str:
    """The text form of a memory id starts with this: "3f2a9c1e7b4d" → "3f2a9c1e-7b4d"."""
    return f"{id12_[:8]}-{id12_[8:12]}"


def marker_for(memory_id: str, sha256: str) -> str:
    """The marker of a memory at a content hash."""
    return f"loom:{id12(memory_id)}.{sha256[:8]}"


def parse_marker(marker: str) -> tuple[str, str]:
    """(id12, sha8) of a marker: "loom:a.b" → ("a", "b")."""
    id_part, _, sha_part = marker.removeprefix("loom:").partition(".")
    return id_part, sha_part


def loaded_path(path: str) -> bool:
    """A file Claude Code or Codex loads from the repository by itself: AGENTS.md, CLAUDE.md
    or AGENTS.override.md at any depth (.claude/CLAUDE.md included), and .claude/rules/**/*.md.
    A reviewer may move a line into any of them and tracking follows the marker. Which client
    loads the file is the marker's `loaded_by`, which only the plugin can work out from the
    tree."""
    return bool(_LOADED.match(path))
