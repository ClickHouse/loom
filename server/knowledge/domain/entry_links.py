"""The links and facets a worker's upload declares for its document: the shape checks the
put runs before it keeps them with the source's copy.

A table or push source's row may declare links (`relation`, `target` and optional
string `attributes`) and facets (field name to values). The put keeps each well-formed
entry in the copy's document row, under ENTRY_LINKS_KEY and ENTRY_FACETS_KEY of its
metadata, and counts the rest, so one malformed entry costs a count and never the
document. The relation registry and the source's profile are read by the copy's derive
(`declared_links.entry_links`, `facet_rules.facets_contributor`), not here.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Final

from server.identity.domain.relations import ADDRESS_CHARS, NAME_CHARS
from server.knowledge.domain.addresses import ADDRESS_CHARS_MAX
from server.settings.catalog import RELATION_ATTRIBUTES_CEILING

# The copy's metadata keys of the kept entries.
ENTRY_LINKS_KEY: Final = "entry_links"
ENTRY_FACETS_KEY: Final = "entry_facets"
# The put's bounds on one upload's entries. The put model states the link and field counts,
# the table reader trims a row to the link and facet ones (`test_worker_put_bounds_parity.py`)
# and two replicas keep the same entries of one upload, so every build holds the same numbers.
ENTRY_LINKS_MAX: Final = 200  # not a setting: the put wire's bound, in links
ENTRY_FACETS_MAX: Final = 32  # not a setting: the same bound, in fields an upload names
ENTRY_FACET_VALUES_MAX: Final = 50  # not a setting: the same bound, in values a field keeps
FACET_NAME_CHARS_MAX: Final = 64  # not a setting: the same bound, in a field name's characters
FACET_VALUE_CHARS_MAX: Final = 256  # not a setting: the same bound, in a value's characters
# A link's bounds are the largest the relation registry takes, so the put drops no link for
# a field bound; ENTRY_LINKS_CHARS_MAX still caps the total. The write checks each link
# against the registry.
RELATION_CHARS_MAX: Final = NAME_CHARS  # `relations.NAME_RE`'s bound on a relation name
TARGET_CHARS_MAX: Final = ADDRESS_CHARS_MAX  # the longest address a link may target
ATTRIBUTES_MAX: Final = RELATION_ATTRIBUTES_CEILING  # the most a relation may ever declare
ATTRIBUTE_KEY_CHARS_MAX: Final = NAME_CHARS  # the same bound on an attribute's name
ATTRIBUTE_VALUE_CHARS_MAX: Final = ADDRESS_CHARS  # the longest value: an address attribute's
# The characters a copy's kept links, and its kept facets, take as its metadata stores
# them (ASCII JSON), each entry's text counted, so the entries stay small beside the row's
# own fields. The entries past them, in order, are not kept.
ENTRY_LINKS_CHARS_MAX: Final = 65_536  # not a setting: the stored copy's bound, in characters
ENTRY_FACETS_CHARS_MAX: Final = 16_384  # not a setting: the same bound, for the facets
# The metadata keys a copy's document row alone keeps: no chunk row needs them.
DOCUMENT_ONLY_KEYS: Final = frozenset({ENTRY_LINKS_KEY, ENTRY_FACETS_KEY})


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


def _chars(value: Any) -> int:
    """The characters `value` takes in a copy's metadata, which stores ASCII JSON."""
    return len(json.dumps(value))


def clean_links(raw: Sequence[object]) -> tuple[list[EntryLink], int]:
    """The links of `raw` to keep, in order, and how many were not: each object with a
    relation and a target within their bounds and string attributes within theirs is
    kept while the kept ones take at most ENTRY_LINKS_CHARS_MAX. As for facet values,
    the first well-formed link that would pass that total is not kept, and neither is
    any link after it, a smaller one included. A link is not checked against the
    relation registry."""
    kept: list[EntryLink] = []
    spent = 0
    for link in map(_link, raw):
        if link is not None:
            spent += _chars(asdict(link))
            if spent <= ENTRY_LINKS_CHARS_MAX:
                kept.append(link)
    return kept, len(raw) - len(kept)


def clean_facets(raw: Mapping[str, object]) -> tuple[dict[str, list[str]], int]:
    """The facet values of `raw` to keep, by field, and how many values were not: each
    string value within its bound is kept once, in order, up to ENTRY_FACET_VALUES_MAX a
    field, while the kept names and values take at most ENTRY_FACETS_CHARS_MAX. A
    dropped value counts once; a field whose name is blank, padded or over its bound, or
    whose values are no list, counts each of its values, at least 1. A field with no
    value kept is left out."""
    kept: dict[str, list[str]] = {}
    dropped = 0
    spent = 0
    for name, values in raw.items():
        if _text(name, FACET_NAME_CHARS_MAX) != name or not isinstance(values, list):
            dropped += max(1, len(values)) if isinstance(values, list) else 1
            continue
        held = [_text(value, FACET_VALUE_CHARS_MAX) for value in values]
        unique = list(dict.fromkeys(value for value in held if value is not None))
        dropped += held.count(None) + max(0, len(unique) - ENTRY_FACET_VALUES_MAX)
        spent += _chars(name)
        fits = []
        for value in unique[:ENTRY_FACET_VALUES_MAX]:
            spent += _chars(value)
            if spent <= ENTRY_FACETS_CHARS_MAX:
                fits.append(value)
        dropped += min(len(unique), ENTRY_FACET_VALUES_MAX) - len(fits)
        if fits:
            kept[name] = fits
    return kept, dropped


def without_entries(metadata: Mapping[str, Any]) -> dict[str, Any] | None:
    """`metadata` without DOCUMENT_ONLY_KEYS; None when it holds neither."""
    if metadata.keys().isdisjoint(DOCUMENT_ONLY_KEYS):
        return None
    return {key: value for key, value in metadata.items() if key not in DOCUMENT_ONLY_KEYS}


__all__ = [
    "ATTRIBUTES_MAX",
    "DOCUMENT_ONLY_KEYS",
    "ENTRY_FACETS_CHARS_MAX",
    "ENTRY_FACETS_KEY",
    "ENTRY_FACETS_MAX",
    "ENTRY_FACET_VALUES_MAX",
    "ENTRY_LINKS_CHARS_MAX",
    "ENTRY_LINKS_KEY",
    "ENTRY_LINKS_MAX",
    "EntryLink",
    "clean_facets",
    "clean_links",
    "without_entries",
]
