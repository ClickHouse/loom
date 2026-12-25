"""Which of its class's graph tables a namespace's index is placed in, within the part
budget.

A class can have several graph tables (`classes.CLASS_TABLES`, `IndexSpec.tables`), so
the active parts of its graphs spread over several tables, each within
`vector_index_part_budget`. A build that begins from nothing places the namespace's
index once, in the table with the most room under the budget, the first of those on a
tie (`choose`), and writes the choice to the namespace's table slot
(`IndexSpec.table_slot`, `record`). The
namespace stays there: every later build, writer and search reads that table, and so
does a build begun again after the method was turned off. A namespace with no slot row
is in the class's first table, where every index built before the class had more is.

The tables offered are the first `vector_index_tables_per_class` of the class, and only
the first while a process below the migration that creates the others is live
(`IndexSpec.tables_migration`): such a process neither writes nor erases rows in them,
and no slot row is written meanwhile. A build is held (`Placement.table` None) when every
table offered is at the part budget, when a managed service holds four times the budget
over every table, or when `vector_index_parts_per_org_max` is below 1 and the org's
partitions hold that share of the budget in every table that has room. A held build
holds no partition and keeps its namespace on its scan. Inserts never read any of this:
a write is never refused for the part budget.

A part count that cannot be read raises: the caller begins nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from server.core.repo_base import _CHClient
from server.core.vectors.index import budget
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexSpec
from server.settings import VECTOR_ORG_PARTS_SETTING, VECTOR_PART_BUDGET_SETTING, settings


@dataclass
class Counted:
    """The part counts one caller has read, so each is read once however many indexes
    it places: of each graph table, and of each (graph table, org)."""

    tables: dict[str, int] = field(default_factory=dict)
    orgs: dict[tuple[str, str], int] = field(default_factory=dict)

    async def table(self, table: str, *, ch: _CHClient | None = None) -> int:
        if table not in self.tables:
            self.tables[table] = await budget.table_parts(table, ch=ch)
        return self.tables[table]

    async def org(self, table: str, org: str, *, ch: _CHClient | None = None) -> int:
        if (table, org) not in self.orgs:
            self.orgs[table, org] = await budget.org_parts(table, org, ch=ch)
        return self.orgs[table, org]


@dataclass(frozen=True)
class Placement:
    """Where a namespace's index goes: its graph table, or None when the build is held
    behind `limit`, the setting every table offered is at; `parts` holds the active
    parts read of each table offered."""

    table: str | None
    limit: str | None = None
    parts: Mapping[str, int] = field(default_factory=dict)


def offered(spec: IndexSpec, *, fleet_ready: bool) -> tuple[str, ...]:
    """The graph tables a new index of `spec` may be placed in: the first
    `vector_index_tables_per_class` of the class, and the first alone while a process
    below `spec.tables_migration` is live (`fleet_ready` false)."""
    tables = spec.tables
    if not fleet_ready:
        return tables[:1]
    return tables[: max(1, min(settings.vector_index_tables_per_class, len(tables)))]


async def choose(
    spec: IndexSpec,
    org: str,
    *,
    fleet_ready: bool,
    counted: Counted | None = None,
    ch: _CHClient | None = None,
) -> Placement:
    """The table a new index of the org would be placed in now, read only: the offered
    table (`offered`) with the fewest active parts under the part budget, the first of
    those on a tie, within the org's share of the budget; else a held placement naming
    the setting. A class with one graph table is placed there with no read. `counted`
    keeps the counts read, for a caller that places several indexes at once."""
    tables = offered(spec, fleet_ready=fleet_ready)
    if len(spec.tables) == 1:
        return Placement(tables[0])
    counted = counted if counted is not None else Counted()
    limit = settings.vector_index_part_budget
    parts = {table: await counted.table(table, ch=ch) for table in tables}
    if await budget.managed_service(ch=ch):
        if await budget.service_parts(ch=ch) >= budget.service_part_budget():
            return Placement(None, limit=VECTOR_PART_BUDGET_SETTING, parts=parts)
    room = [table for table in tables if parts[table] < limit]
    if not room:
        return Placement(None, limit=VECTOR_PART_BUDGET_SETTING, parts=parts)
    share = settings.vector_index_parts_per_org_max
    if share < 1.0:
        room = [t for t in room if await counted.org(t, org, ch=ch) < share * limit]
        if not room:
            return Placement(None, limit=VECTOR_ORG_PARTS_SETTING, parts=parts)
    table = min(room, key=lambda t: (parts[t], tables.index(t)))
    return Placement(table, parts=parts)


async def record(
    spec: IndexSpec,
    org: str,
    namespace: str,
    table: str,
    *,
    fleet_ready: bool,
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """Record `table`, which `choose` gave, as the namespace's table slot: once every live
    process knows the class's graph tables (`fleet_ready`), and for a class with more
    than one. Before that the namespace is in the first table, where a namespace with no
    slot row is read."""
    if fleet_ready and len(spec.tables) > 1:
        await index_state.write_table(spec, org, namespace, table, actor=actor, ch=ch)
