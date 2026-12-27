"""Which of its graph tables a namespace's index is placed in, within the part budget.

An index can have several graph tables, those of the base table it indexes
(`classes.CLASS_TABLES`, `IndexSpec.tables`), so the active parts of its graphs spread
over several tables, each within
`vector_index_part_budget`. A build that begins from nothing places the namespace's
index once, in the table with the most room under the budget, the first of those on a
tie (`choose`), and writes the choice to the namespace's graph slot
(`IndexSpec.graph_slot`, `record`). The namespace stays there: every later build, writer
and search reads that table, and so does a build begun again after the method was turned
off. A namespace with no slot row is in the index's first table, until a build begins
from nothing for it again: once its index has been turned off and dropped, it is placed
like a new one.

The tables offered are the first `vector_index_tables_per_class` of the index. A build
is held (`Placement.table` None) when every table offered is at the part budget, when a
managed service holds four times the budget over all its tables
(`Placement.service_parts`), or when `vector_index_parts_per_org_max` is below 1 and the
org's partitions hold that share of the budget in every table that has room. A held
build holds no partition, no write copies a row for it (`domain.copy_tables`), and its
namespace's searches read its fallback (`methods.fallback_of`). Inserts never read any of
this: a write is never refused for the part budget.

While a process below the migration that creates the index's other tables is live
(`IndexSpec.tables_migration`), every build is placed in the first table with no part
count read, and no slot row is written: such a process reads, writes and erases that
table alone, holds no build for the part budget, and would begin a build held before it
was placed at once, past the bound in flight, since it reads a `held` row as a build
that holds partitions.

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
    it places: of each graph table, of each (graph table, org), and on a managed
    service, of the whole service. A placement counts the partition it adds
    (`placed`), so the next placement of the same caller weighs it."""

    tables: dict[str, int] = field(default_factory=dict)
    orgs: dict[tuple[str, str], int] = field(default_factory=dict)
    service: int | None = None

    async def table(self, spec: IndexSpec, table: str, *, ch: _CHClient | None = None) -> int:
        if table not in self.tables:
            self.tables[table] = await budget.table_parts(spec, table, ch=ch)
        return self.tables[table]

    async def org(
        self, spec: IndexSpec, table: str, org: str, *, ch: _CHClient | None = None
    ) -> int:
        if (table, org) not in self.orgs:
            self.orgs[table, org] = await budget.org_parts(spec, table, org, ch=ch)
        return self.orgs[table, org]

    async def service_parts(self, *, ch: _CHClient | None = None) -> int:
        if self.service is None:
            self.service = await budget.service_parts(ch=ch)
        return self.service

    def placed(self, table: str, org: str) -> None:
        """Count the partition an index placed in `table` adds: one part more in the
        table, in the org's share of it and in the service, where each was read."""
        if table in self.tables:
            self.tables[table] += 1
        if (table, org) in self.orgs:
            self.orgs[table, org] += 1
        if self.service is not None:
            self.service += 1


@dataclass(frozen=True)
class Placement:
    """Where a namespace's index goes: its graph table, or None when the build is held
    behind `limit`, the setting every table offered is at ('' for a placed one);
    `parts` holds the active parts read of each table offered, and `service_parts` the
    managed service's, when they held it."""

    table: str | None
    limit: str = ""
    parts: Mapping[str, int] = field(default_factory=dict)
    service_parts: int | None = None


def offered(spec: IndexSpec) -> tuple[str, ...]:
    """The graph tables a new index of `spec` may be placed in: the first
    `vector_index_tables_per_class` of its graph tables (`IndexSpec.tables`)."""
    tables = spec.tables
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
    the setting. An index with one graph table, and any index while a process below
    `spec.tables_migration` is live (`fleet_ready` false), is placed in its first table
    with no read. `counted` keeps the counts read, for a caller that places several
    indexes at once."""
    if len(spec.tables) == 1 or not fleet_ready:
        return Placement(spec.index_table)
    tables = offered(spec)
    counted = counted if counted is not None else Counted()
    limit = settings.vector_index_part_budget
    parts = {table: await counted.table(spec, table, ch=ch) for table in tables}
    if await budget.managed_service(ch=ch):
        service = await counted.service_parts(ch=ch)
        if service >= budget.service_part_budget():
            return Placement(
                None, limit=VECTOR_PART_BUDGET_SETTING, parts=parts, service_parts=service
            )
    room = [table for table in tables if parts[table] < limit]
    if not room:
        return Placement(None, limit=VECTOR_PART_BUDGET_SETTING, parts=parts)
    share = settings.vector_index_parts_per_org_max
    if share < 1.0:
        room = [t for t in room if await counted.org(spec, t, org, ch=ch) < share * limit]
        if not room:
            return Placement(None, limit=VECTOR_ORG_PARTS_SETTING, parts=parts)
    table = min(room, key=parts.__getitem__)
    return Placement(table, parts=parts)


async def record(
    spec: IndexSpec,
    org: str,
    namespace: str,
    table: str,
    *,
    fleet_ready: bool,
    actor: str,
) -> None:
    """Record `table`, which `choose` gave, as the namespace's graph slot: once every live
    process knows the index's graph tables (`fleet_ready`), and for an index with more
    than one. Before that the namespace is in the first table, where a namespace with no
    slot row is read."""
    if fleet_ready and len(spec.tables) > 1:
        await index_state.write_graph_slot(spec, org, namespace, table, actor=actor)
