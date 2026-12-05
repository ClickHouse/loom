"""The codes of `curator.status` and the words the server sends for each: the sections a
caller may ask for, the code of each finding with its `title`, and the code a section
answers when it cannot be computed. A surface prints the title it is sent, so every
surface says the same words."""

from __future__ import annotations

from typing import Literal, get_args

Section = Literal["proposals", "flagged", "stale"]
SECTIONS: tuple[Section, ...] = get_args(Section)

# flagged: an accepted fact reported harmful, or relied on by runs graded fail
HARM_REPORTED = "harm_reported"
GRADED_FAILS = "graded_fails"
# stale: a fact whose linked code changed, or whose source document changed
STALE_LINK = "stale_link"
SOURCE_CHANGED = "source_changed"

FINDING_TITLES: dict[str, str] = {
    HARM_REPORTED: "Reported harmful",
    GRADED_FAILS: "Relied on by runs graded fail",
    STALE_LINK: "Linked code changed",
    SOURCE_CHANGED: "Source document changed",
}

# A section whose read reached its scan cap: its list would be cut, so it lists nothing.
TOO_LARGE = "too_large"

# The one write that fixes a flagged or stale fact, and what keeps it from overwriting a
# change made since the report.
APPLY_OP = "memory.update_by_id"
APPLY_GUARD = (
    "if_match_sha256: the write is refused with PRECONDITION_FAILED when the fact "
    "changed after this report."
)


def link_ref(path: str, qualified_name: str) -> str:
    """Where a stale link points: the file, then the definition when the link names one."""
    return f"{path}::{qualified_name}" if qualified_name else path


# A namespace's curator mode (`loom.namespaces.curator_mode`): whether a scheduled pass
# reads the namespace. `findings` reports what `curator.status` reports and calls no model.
# The modes this build accepts on a write; a read serves the stored word as it is, so a
# mode a newer build stored is neither refused nor rewritten.
Mode = Literal["off", "findings"]
MODE_OFF = "off"

# The number of the migration that adds the column, which a fleet gate compares with
# every replica's schema version. tests/unit/test_namespace_curator_mode.py ties it to
# the file.
CURATOR_MODE_MIGRATION = 123


def stored_mode(raw: object) -> str:
    """The mode a registry row holds: a row that never set one stores '' and reads off."""
    return str(raw or "") or MODE_OFF
