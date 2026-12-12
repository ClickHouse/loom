"""The marker an instruction-file line carries for a memory, and the files that count."""

from __future__ import annotations

import pytest

from server.memory.domain.instruction_lines import (
    NIL_ID,
    id12,
    loaded_path,
    marker_for,
    parse_marker,
    uuid_prefix,
)

_ID = "3F2A9C1E-7B4D-4E5F-8A9B-0C1D2E3F4A5B"
_SHA = "9e1c22ab" + "0" * 56


def test_marker_for_and_parse_roundtrip() -> None:
    marker = marker_for(_ID, _SHA)
    assert marker == "loom:3f2a9c1e7b4d.9e1c22ab"
    assert parse_marker(marker) == ("3f2a9c1e7b4d", "9e1c22ab")
    assert parse_marker(marker)[0] == id12(_ID)


def test_uuid_prefix_form() -> None:
    # The text form of the memory id starts with the prefix, so a locate can match it.
    prefix = uuid_prefix(id12(_ID))
    assert prefix == "3f2a9c1e-7b4d"
    assert _ID.lower().startswith(prefix)
    assert id12(NIL_ID) == "000000000000"


@pytest.mark.parametrize(
    ("path", "loaded"),
    [
        ("AGENTS.md", True),
        ("CLAUDE.md", True),
        ("AGENTS.override.md", True),
        ("sub/dir/AGENTS.md", True),
        (".claude/CLAUDE.md", True),
        (".claude/rules/sql.md", True),
        (".claude/rules/area/deep.md", True),
        ("GEMINI.md", False),
        ("README.md", False),
        ("agents.md", False),
        ("docs/AGENTS.md.bak", False),
        (".claude/skills/x/SKILL.md", False),
        (".claude/rules/notes.txt", False),
        ("", False),
    ],
)
def test_loaded_path(path: str, loaded: bool) -> None:
    assert loaded_path(path) is loaded
