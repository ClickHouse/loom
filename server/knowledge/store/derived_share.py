"""The deleted-row share of the link, alias, facet and entity tables: per table, one
statement over its active parts, without FINAL, that reads the tombstone column, plus the
delete mask of a part that has one, and returns every row and the tombstones among them.
The table names come from the closed DERIVED_TABLES and are written into the statement; no
caller's value reaches it."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from server.core.ch import statement_timeout
from server.core.repo_base import _CHClient, _default_client

# Each derived table and the predicate that marks its tombstone rows: the link, alias and
# facet tables, each with the copy a view keeps of it under another key, which merges on
# its own, and the entity records. The keys are the gauges' `table` values, so the list
# bounds that label.
DERIVED_TABLES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "item_links": "removed != 0",
        "item_link_ends": "removed != 0",
        "address_aliases": "removed != 0",
        "address_alias_owners": "removed != 0",
        "document_facets": "removed != 0",
        "document_facet_items": "removed != 0",
        "entity_records": "state = 'retired'",
    }
)

# not a setting: the one-byte column of a 200M-row table is about 200 MB, and a part's
# one-byte delete mask as much again, so seven statements at this bound stay inside the
# pass's 900 s deadline
STATEMENT_S: Final = 120.0

# Both counts come from one read of the same parts, so they agree with each other.
_STATEMENTS: Final[Mapping[str, str]] = MappingProxyType(
    {
        table: f"SELECT count() AS row_count, countIf({deleted}) AS deleted_rows FROM loom.{table}"
        for table, deleted in DERIVED_TABLES.items()
    }
)


@dataclass(frozen=True, slots=True)
class TableShare:
    table: str
    rows: int  # every row in the active parts, versions not yet merged included
    deleted_rows: int  # the tombstones among them

    @property
    def share(self) -> float:
        """Tombstone rows over rows; 0.0 for an empty table."""
        return self.deleted_rows / self.rows if self.rows else 0.0


async def table_share(table: str, *, ch: _CHClient | None = None) -> TableShare:
    """One derived table's rows and tombstone rows. KeyError for a name outside
    DERIVED_TABLES, before any statement is sent."""
    sql = _STATEMENTS[table]
    with statement_timeout(STATEMENT_S):
        # An aggregate with no GROUP BY answers one row; `or {}` only narrows the type.
        row = await (ch or _default_client()).query_one(sql) or {}
    return TableShare(table, int(row["row_count"]), int(row["deleted_rows"]))
