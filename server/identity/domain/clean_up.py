"""What a namespace's daily clean-up expires on its own (`loom.namespaces.clean_up_auto`)."""

from __future__ import annotations

from typing import Literal, get_args

# '' is off; the other two name the records the clean-up takes.
CleanUpAuto = Literal["", "misleading", "misleading_and_unused"]


def clean_up_auto_of(value: object) -> CleanUpAuto:
    """The stored choice; '' for a word this build does not know, so it expires nothing."""
    return next((c for c in get_args(CleanUpAuto) if c == value), "")
