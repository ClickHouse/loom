"""The fleet marks a decision writer reads before it stores a record key an older build
would drop or write differently (docs/architecture/rolling-upgrades.md).

An older build's record write keeps only the keys its own decision schema names, so its
`decision.outcome` or correction of a record would drop a key this build stored. Every
key the lineage migration adds is written only once every live server runs it
(`lineage_ready`); the people fields also wait for every live server to judge them in a
person erasure (`people_ready`); a mined decision's placement among the extractor's
decisions, the lineage columns of its edges and the `email` and `issue` origins also wait
for every live server to keep one record per mined decision (`versions_ready`), since an
older build revises such a row in place from any one source, deletes it when one source
stops stating it, and does not list those origins on its reads. An older build writes a
record with no `revision`, or with the one of the record it replaces, so the revision is
stamped only once every live server stamps it (`revision_ready`). The decision maker
backfill starts once no live server stores the decision extractor as a mined decision's
maker (`maker_backfill_ready`). A mined decision's lineage links are written once every
live server also sends them and deletes them with what it purges or a privacy removal
takes (`links_ready`), since an older build's purge and privacy cascade leave them. An
older build writes a decision's record without the removals its row carries, so a decision
carries removals only once every live server keeps them on its record (`removals_ready`).
A removal strips a version for its remaining sources to state again only once every live
server holds the re-derivation table and serves a stripped version as one being updated
(`rederive_ready`); before, such a version is purged. A per-item document is mined into
its namespace's mirror only once every live server reads a decision there through its
item's list, and keeps one record per mined decision with its people fields
(`per_item_ready`), since an older build reads no decision in a mirror. Under the
Postgres memory authority a decision, requirement, hypothesis or experiment record is
written beside a row a labelled write stored in the namespace's derived shadow only once
every live server judges its record by its writer's newest shared row under either name
(`shadow_records_ready`, checked by `kind_records.require_shadow_records`), since an
older build judges it by the namespace's row alone and serves it to a reader the shadow
row's removals leave out. Each answer is the cached fleet read (`instances.fleet_at_cached`): an
unread fleet answers no.
"""

from __future__ import annotations

from server.core import instances
from server.erasure.domain.scopes import PERSON_DECISION_MIGRATION
from server.memory.domain.decision_categories import DECISION_CATEGORIES_MIGRATION
from server.memory.domain.decision_lineage_links import DECISION_LINKS_MIGRATION
from server.memory.domain.decision_rederive import DECISION_REDERIVE_MIGRATION
from server.memory.domain.decision_schema import (
    DECISION_LINEAGE_MIGRATION,
    DECISION_REMOVALS_MIGRATION,
    DECISION_REVISION_MIGRATION,
    DECISION_SHADOW_MIGRATION,
)
from server.memory.domain.decision_scope import DECISION_SCOPE_MIGRATION
from server.memory.domain.decision_versions import DECISION_VERSIONS_MIGRATION


async def lineage_ready() -> bool:
    """Whether every live server keeps the decision record keys of the lineage migration
    through its own record writes."""
    return await instances.fleet_at_cached(DECISION_LINEAGE_MIGRATION)


async def people_ready() -> bool:
    """Whether every live server keeps a decision's people fields and judges them in a
    person erasure: the lineage mark and the person erasure's decision mark."""
    return await lineage_ready() and await instances.fleet_at_cached(PERSON_DECISION_MIGRATION)


async def revision_ready() -> bool:
    """Whether every live server stamps each decision record it writes with the key's
    revision, so every record raises it by one."""
    return await instances.fleet_at_cached(DECISION_REVISION_MIGRATION)


async def maker_backfill_ready() -> bool:
    """Whether every live server runs the build that never stores the decision extractor
    as a mined decision's maker, so none writes it again behind the backfill."""
    return await instances.fleet_at_cached(DECISION_CATEGORIES_MIGRATION)


async def versions_ready() -> bool:
    """Whether every live server keeps one record per mined decision, with the people
    fields: the people marks and the versions mark."""
    return await people_ready() and await instances.fleet_at_cached(DECISION_VERSIONS_MIGRATION)


async def links_ready() -> bool:
    """Whether every live server keeps one record per mined decision and sends its lineage
    links, deleting them with the decision and with a source a privacy removal takes: the
    versions marks and the links mark."""
    return await versions_ready() and await instances.fleet_at_cached(DECISION_LINKS_MIGRATION)


async def removals_ready() -> bool:
    """Whether every live server writes a decision's record and field rows with the
    removals its row carries, so a rewrite of the decision keeps them on its record."""
    return await instances.fleet_at_cached(DECISION_REMOVALS_MIGRATION)


async def shadow_records_ready() -> bool:
    """Whether every live server's Postgres reads judge a kind's record (a decision's,
    requirement's, hypothesis's or experiment's) by its writer's newest shared row under
    the namespace or its derived shadow, so such a record may be written beside a row a
    labelled write stored in the shadow."""
    return await instances.fleet_at_cached(DECISION_SHADOW_MIGRATION)


async def rederive_ready() -> bool:
    """Whether every live server holds `loom.decision_rederivations`, serves a stripped
    version as one being updated and refuses its review, so a removal may strip a version
    for its remaining sources to state again."""
    return await instances.fleet_at_cached(DECISION_REDERIVE_MIGRATION)


async def per_item_ready() -> bool:
    """Whether every live server keeps one record per mined decision with its people
    fields and reads a per-item decision in a mirror through its item's list, so a
    per-item document may be mined into its namespace's mirror: the versions marks and
    the scope mark."""
    return await versions_ready() and await scope_ready()


async def scope_ready() -> bool:
    """Whether every live server reads a decision key that carries a scope (an item's or a
    disambiguated one) and the scope fields of its record: the scope mark."""
    return await instances.fleet_at_cached(DECISION_SCOPE_MIGRATION)
