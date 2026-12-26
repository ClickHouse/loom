"""A person erasure's per-item rows (docs/architecture/speaker-erasure.md, "Per-item
rows"): the derived rows stored in a mirror, or with items, which every surface of a
person erasure shows only to a requester whom every item's list admits. A row's items are
those its label set carries and the person's copies behind a mirror line among its
sources (`copies`). Pure: the preview and the saga read the items and run the check.

A row stored in a mirror has one item, its mirror with no address, which no list admits:
the person erasure lists no row of a mirror. A row of a label set whose items cannot all
be read (one lost to an erasure of its mirror, or a set the read does not find) carries
`label_scope.RETIRED_ITEM`, which no list admits either.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from typing import Final

from server.core.label_scope import ItemRef
from server.core.naming import is_mirror_name, target_of

# The first build whose person erasure tells per-item rows apart, a row built from one of
# the person's copies behind a mirror line included, records each copy its preview matched
# (a `preview_doc` row in state `mirror`, under the mirror) and erases the copies behind a
# line its request includes as sources of the rows built from them: past the migration
# that adds `per_item` to loom.speaker_outside_rows and the one that indexes
# `label_set_id` for the preview's search from the copies. A confirmation whose preview
# record holds a per-item row or a `mirror` row is accepted, and a preview searches the
# copies, only once every live replica runs it.
# tests/unit/test_erasure_census_speaker.py ties it to the file. Not a setting.
PERSON_PER_ITEM_MIGRATION: Final = 439


def copies(sources: Iterable[Sequence[str]]) -> tuple[ItemRef, ...]:
    """The person's copies behind a mirror line among a row's `sources` ((namespace,
    address) pairs, as found or as recorded): items of the row beside its label's."""
    return tuple(ItemRef(str(ns), str(uri)) for ns, uri in sources if is_mirror_name(str(ns)))


def is_per_item(namespace: str, items: Collection[ItemRef]) -> bool:
    """Whether a row of `namespace` (as stored: a shadow row's shadow) with `items` (those
    its label set carries and its `copies`) is per-item: it is stored in a mirror, or it
    has one."""
    return is_mirror_name(target_of(namespace)) or bool(items)


def row_items(namespace: str, items: Iterable[ItemRef]) -> tuple[ItemRef, ...]:
    """The items whose lists decide who sees a row of `namespace` with `items` (those its
    label set carries and its `copies`), sorted: a mirror's row has its mirror alone, with
    no address."""
    target = target_of(namespace)
    if is_mirror_name(target):
        return (ItemRef(target, ""),)
    return tuple(sorted(set(items)))


def admitted(items: Collection[ItemRef], checked: Collection[ItemRef]) -> bool:
    """Whether every one of a per-item row's `items` is in `checked`, the items the check
    admits: never a row with no item, a mirror's own item or the retired marker (neither
    has an address)."""
    return bool(items) and all(bool(i.source_uri) and i in checked for i in items)


def line_of(items: Iterable[ItemRef], codes: Sequence[str]) -> str:
    """The mirror line a per-item row counts on: of `codes` (the mirror codes of the lines
    in reach, sorted), the first whose mirror holds one of `items`, so a row with items
    behind two lines counts once; '' when none does."""
    mirrors = {i.mirror for i in items}
    return next((code for code in codes if code in mirrors), "")


def distinct_items(rows: Iterable[Iterable[ItemRef]]) -> list[ItemRef]:
    """The items of `rows` (each row's items) a check can admit, each once and sorted: none
    of a mirror's own item or the retired marker."""
    return sorted({i for items in rows for i in items if i.source_uri})


__all__ = [
    "PERSON_PER_ITEM_MIGRATION",
    "admitted",
    "copies",
    "distinct_items",
    "is_per_item",
    "line_of",
    "row_items",
]
