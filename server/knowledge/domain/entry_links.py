"""The links and facets a worker's upload declares for its document: the shape checks the
put runs before it keeps them with the source's copy.

A table or push source's row may declare links (`relation`, `target` and optional
string `attributes`) and facets (field name to values). The put keeps each well-formed
entry in the copy's metadata, under ENTRY_LINKS_KEY and ENTRY_FACETS_KEY, and counts the
rest, so one malformed entry costs a count and never the document. The relation registry
and the source's profile are not read here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

# The copy's metadata keys of the kept entries.
ENTRY_LINKS_KEY: Final = "entry_links"
ENTRY_FACETS_KEY: Final = "entry_facets"
# Not settings: the put's bounds on one upload's entries.
ENTRY_LINKS_MAX: Final = 200
ENTRY_FACETS_MAX: Final = 32  # fields an upload names
ENTRY_FACET_VALUES_MAX: Final = 50  # values a field keeps
RELATION_CHARS_MAX: Final = 64
TARGET_CHARS_MAX: Final = 2048
ATTRIBUTES_MAX: Final = 16
ATTRIBUTE_KEY_CHARS_MAX: Final = 64
ATTRIBUTE_VALUE_CHARS_MAX: Final = 512
FACET_NAME_CHARS_MAX: Final = 64
FACET_VALUE_CHARS_MAX: Final = 256


@dataclass(frozen=True)
class EntryLink:
    """One declared link: a relation verb, the target it points at, as the row names it,
    and string attributes."""

    relation: str
    target: str
    attributes: Mapping[str, str] = field(default_factory=dict)


def _text(value: object, most: int) -> str | None:
    """`value` without surrounding space, when it is a string UTF-8 can write, not
    blank and at most `most` characters; None otherwise."""
    if not isinstance(value, str) or not (text := value.strip()) or len(text) > most:
        return None
    try:
        text.encode()
    except UnicodeEncodeError:  # half of a surrogate pair
        return None
    return text


def _link(entry: object) -> EntryLink | None:
    if not isinstance(entry, Mapping):
        return None
    relation = _text(entry.get("relation"), RELATION_CHARS_MAX)
    target = _text(entry.get("target"), TARGET_CHARS_MAX)
    attributes = entry.get("attributes")
    if attributes is None:  # absent or JSON null: no attributes
        attributes = {}
    if (
        relation is None
        or target is None
        or not isinstance(attributes, Mapping)
        or len(attributes) > ATTRIBUTES_MAX
    ):
        return None
    kept: dict[str, str] = {}
    for key, value in attributes.items():
        name = _text(key, ATTRIBUTE_KEY_CHARS_MAX)
        held = _text(value, ATTRIBUTE_VALUE_CHARS_MAX)
        if name is None or held is None:
            return None
        kept[name] = held
    return EntryLink(relation, target, kept)


def clean_links(raw: Sequence[object]) -> tuple[list[EntryLink], int]:
    """The links of `raw` to keep, in order, and how many were not: each object with a
    relation and a target within their bounds and string attributes within theirs is
    kept. A link is not checked against the relation registry."""
    kept = [link for link in map(_link, raw) if link is not None]
    return kept, len(raw) - len(kept)


def clean_facets(raw: Mapping[str, object]) -> tuple[dict[str, list[str]], int]:
    """The facet values of `raw` to keep, by field, and how many values were not: each
    string value within its bound is kept once, in order, up to ENTRY_FACET_VALUES_MAX a
    field. A dropped value counts once; a field whose name is blank, padded or over its
    bound, or whose values are no list, counts each of its values, at least 1. A field
    with no value kept is left out."""
    kept: dict[str, list[str]] = {}
    dropped = 0
    for name, values in raw.items():
        if _text(name, FACET_NAME_CHARS_MAX) != name or not isinstance(values, list):
            dropped += max(1, len(values)) if isinstance(values, list) else 1
            continue
        held = [_text(value, FACET_VALUE_CHARS_MAX) for value in values]
        unique = list(dict.fromkeys(value for value in held if value is not None))
        dropped += held.count(None) + max(0, len(unique) - ENTRY_FACET_VALUES_MAX)
        if unique:
            kept[name] = unique[:ENTRY_FACET_VALUES_MAX]
    return kept, dropped


__all__ = [
    "ATTRIBUTES_MAX",
    "ENTRY_FACETS_KEY",
    "ENTRY_FACETS_MAX",
    "ENTRY_FACET_VALUES_MAX",
    "ENTRY_LINKS_KEY",
    "ENTRY_LINKS_MAX",
    "EntryLink",
    "clean_facets",
    "clean_links",
]
