"""Whether a namespace lets a read group by a person-typed facet
(docs/features/namespaces-and-sharing.md, Person grouping).

`allow`, the default, or `deny`: under `deny` in any namespace a request reads, a facet
count or a facets group-by over a person field is refused; a filter on one person and an
aggregate that does not group by the field still work. A value this build does not know
denies."""

from __future__ import annotations

from typing import Final, Literal

# The migration that adds `loom.namespaces.facet_person_grouping`. An older build's
# `namespace.register` writes the row without the column, which reads `allow` again, so a
# change is written only once every live replica runs it.
FACET_GROUPING_MIGRATION: Final = 388
COLUMN: Final = "facet_person_grouping"
ALLOW: Final = "allow"
# The declared value type a grouping is checked for.
PERSON: Final = "person"

GroupingPolicy = Literal["allow", "deny"]


def denies(stored: object) -> bool:
    """True unless the stored value is exactly `allow`: a value this build does not know
    refuses."""
    return stored != ALLOW


def served(stored: object) -> GroupingPolicy:
    """The stored value as the reads serve it: `deny` for every value that denies."""
    return "deny" if denies(stored) else "allow"
