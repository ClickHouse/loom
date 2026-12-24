"""A person erasure's per-item rows (docs/architecture/speaker-erasure.md, "Per-item
rows"): the derived rows stored in a mirror, or whose label set carries items, which
every surface of a person erasure shows only to a requester whom every item's list
admits. Pure: the preview and the saga read the items and run the check.

A row stored in a mirror has one item, its mirror with no address, which no list admits:
the person erasure lists no row of a mirror. A row of a label set whose items cannot all
be read (one lost to an erasure of its mirror, or a set the read does not find) carries
`label_scope.RETIRED_ITEM`, which no list admits either.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from typing import Final, Protocol

from server.core.label_scope import ItemRef
from server.core.naming import is_mirror_name, target_of

# The migration that adds `per_item` to loom.speaker_outside_rows: the first build whose
# person erasure tells per-item rows apart. A confirmation whose preview record holds one
# is accepted only once every live replica runs it, and a writer of per-item label
# entries waits for it too. tests/unit/test_erasure_census_speaker.py ties it to the
# file. Not a setting.
PERSON_PER_ITEM_MIGRATION: Final = 400


class HasItems(Protocol):
    @property
    def per_item(self) -> tuple[ItemRef, ...]: ...


def is_per_item(namespace: str, items: Collection[ItemRef]) -> bool:
    """Whether a row of `namespace` (as stored: a shadow row's shadow) whose label set
    carries `items` is per-item: it is stored in a mirror, or its label carries one."""
    return is_mirror_name(target_of(namespace)) or bool(items)


def row_items(namespace: str, items: Iterable[ItemRef]) -> tuple[ItemRef, ...]:
    """The items whose lists decide who sees a row of `namespace` whose label set carries
    `items`, sorted: a mirror's row has its mirror alone, with no address."""
    target = target_of(namespace)
    if is_mirror_name(target):
        return (ItemRef(target, ""),)
    return tuple(sorted(set(items)))


def admitted(items: Collection[ItemRef], checked: Collection[ItemRef]) -> bool:
    """Whether every one of a per-item row's `items` is in `checked`, the items the check
    admits: never a row with no item, a mirror's own item or the retired marker (neither
    has an address)."""
    return bool(items) and all(bool(i.source_uri) and i in checked for i in items)


def line_of(items: Iterable[ItemRef], lines: Collection[str]) -> str:
    """The mirror line a per-item row counts on: of `lines` (the mirror codes of the lines
    in reach), the first in code order whose mirror holds one of `items`, so a row with
    items behind two lines counts once; '' when none does."""
    mirrors = {i.mirror for i in items}
    return next((code for code in sorted(lines) if code in mirrors), "")


def distinct_items(rows: Sequence[HasItems]) -> list[ItemRef]:
    """The items of `rows` a check can admit, each once and sorted: none of a mirror's own
    item or the retired marker."""
    return sorted({i for r in rows for i in r.per_item if i.source_uri})


__all__ = [
    "PERSON_PER_ITEM_MIGRATION",
    "HasItems",
    "admitted",
    "distinct_items",
    "is_per_item",
    "line_of",
    "row_items",
]
