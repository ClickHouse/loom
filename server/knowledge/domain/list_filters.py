"""Which knowledge.list filters combine (FR-43). Pure: no I/O.

`delimiter` lists one folder in path order. A filter that orders the list another way or
selects by marks, drafts, protection, properties or hidden text does not combine with it;
every other filter combines with every other one and with the cursor."""

from __future__ import annotations

from collections.abc import Collection

# The fields whose value, when not the default, refuses `delimiter`, in the order a fault
# names them. Each change that adds such a knowledge.list field appends it here.
DELIMITER_EXCLUSIVE: tuple[str, ...] = (
    "order",
    "property_equals",
    "stale",
    "mine",
    "repo",
    "holds_hidden_text",
    "hidden_not_checked",
    "has_open_draft",
    "my_drafts",
    "protected",
)

ONE_FOLDER = "delimiter lists one folder: send at most one uri_prefix"


def combination_fault(fields_set: Collection[str]) -> tuple[str, str] | None:
    """("delimiter", <field>) for the first field of DELIMITER_EXCLUSIVE in `fields_set`
    when `fields_set` holds "delimiter"; None otherwise. `fields_set` names the request's
    fields that hold a value other than their default."""
    if "delimiter" not in fields_set:
        return None
    for name in DELIMITER_EXCLUSIVE:
        if name in fields_set:
            return ("delimiter", name)
    return None


def combination_message(a: str, b: str) -> str:
    """The refusal's sentence: it names the two filters."""
    return f"{a} does not combine with {b}: send one of them"


__all__ = ["DELIMITER_EXCLUSIVE", "ONE_FOLDER", "combination_fault", "combination_message"]
