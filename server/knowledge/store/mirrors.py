"""The mirror registry, `loom.knowledge_mirrors`: which `acl-<24 hex>` namespaces hold a
namespace's mirrored documents (docs/architecture/document-sources.md, The mirror). In
Postgres mode it is the Postgres table of `pg_knowledge_mirrors`; ClickHouse keeps the rows
the first boot copied (`server/knowledge/app/sources_boot.py`), which only the namespace
erasure still writes (`forget_frozen`). The listings stay in ClickHouse in both modes."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from server.core import ch_params, pg
from server.core.ch import decision_reads
from server.core.naming import mirror_name_sql
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.store import pg_knowledge_mirrors

TABLE = "loom.knowledge_mirrors"
LISTINGS = "loom.knowledge_source_listings"


async def mirrors_of(
    org: str, namespaces: list[str], *, live_only: bool = False, ch: _CHClient | None = None
) -> dict[str, str]:
    """Each mirror the namespaces have had, with its namespace, in name order (an erasure
    step binds them, and its mutation tag must not change): every one, written `deleted`
    or not, or with `live_only` those not yet written `deleted`."""
    if not namespaces:
        return {}
    if pg.enabled():
        return await pg_knowledge_mirrors.mirrors_of(org, namespaces, live_only=live_only)
    return await _ch_mirrors_of(org, namespaces, live_only=live_only, ch=ch)


async def _ch_mirrors_of(
    org: str, namespaces: list[str], *, live_only: bool, ch: _CHClient | None
) -> dict[str, str]:
    live = " AND NOT deleted" if live_only else ""
    # However many namespaces are asked, each parameter fits one form field.
    within, bound = ch_params.one_of("namespace", namespaces, "namespaces")
    rows = await (ch or _default_client()).query_all(
        f"SELECT mirror, namespace FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}} AND {within}{live} ORDER BY mirror",
        params={"org": org, **bound},
    )
    return {str(r["mirror"]): str(r["namespace"]) for r in rows}


async def owners_of(
    keys: Sequence[tuple[str, str]], *, live_only: bool = False, ch: _CHClient | None = None
) -> dict[tuple[str, str], str]:
    """The namespace of each (org, mirror) of `keys` the registry names: written `deleted`
    or not, since its namespace's legal holds keep a mirror's copies until its erasure, or
    with `live_only` those not yet written `deleted`, as an item's check reads them."""
    if not keys:
        return {}
    if pg.enabled():
        return await pg_knowledge_mirrors.owners_of(keys, live_only=live_only)
    live = " AND NOT deleted" if live_only else ""
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT org, mirror, namespace FROM {TABLE} FINAL "
        f"WHERE (org, mirror) IN {{keys:Array(Tuple(String, String))}}{live}",
        {"keys": sorted(set(keys))},
        "keys",
    )
    return {(str(r["org"]), str(r["mirror"])): str(r["namespace"]) for r in rows}


async def any_registered(*, ch: _CHClient | None = None) -> bool:
    """Whether the registry names a mirror not written `deleted`, in any org: one read of
    the registry's few rows, never of the documents (`any_live` reads those too). Its
    answer decides the latch at boot, so it is a decision read."""
    if pg.enabled():
        return await pg_knowledge_mirrors.any_live()
    with decision_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT 1 AS live FROM {TABLE} FINAL WHERE NOT deleted LIMIT 1"
        )
    return row is not None


async def any_live(*, ch: _CHClient | None = None) -> bool:
    """Whether any namespace of any org has a mirror not written `deleted`, whose documents
    a namespace erasure has not purged (`loom reconcile` after a Postgres restore). In
    Postgres mode a restore takes the registry back while ClickHouse keeps the documents
    written since, so a document under a mirror's name counts too: a read of the documents'
    namespaces, which the reconcile alone runs. Its answer decides the latch, as the
    registry's does."""
    if await any_registered(ch=ch):
        return True
    if not pg.enabled():
        return False
    with decision_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT 1 AS live FROM loom.documents WHERE {mirror_name_sql()} LIMIT 1"
        )
    return row is not None


async def forget_mirrors(org: str, mirrors: dict[str, str], *, ch: _CHClient | None = None) -> None:
    """Write each mirror `deleted`, so its namespace registered again gets a new one."""
    if mirrors and pg.enabled():
        await pg_knowledge_mirrors.write(org, mirrors, deleted=True)
    elif mirrors:
        rows = [
            {"org": org, "namespace": ns, "mirror": mirror, "deleted": True}
            for mirror, ns in mirrors.items()
        ]
        await (ch or _default_client()).insert(TABLE, rows)


async def add_mirror(org: str, namespace: str, mirror: str, *, ch: _CHClient | None = None) -> None:
    """Register `mirror` as the namespace's live mirror."""
    if pg.enabled():
        await pg_knowledge_mirrors.write(org, {mirror: namespace}, deleted=False)
        return
    await (ch or _default_client()).insert(
        TABLE, [{"org": org, "namespace": namespace, "mirror": mirror, "deleted": False}]
    )


async def forget_frozen(org: str, namespaces: list[str], *, ch: _CHClient | None = None) -> int:
    """In Postgres mode, the namespace erasure's ClickHouse leg: the live mirrors of
    `namespaces` among the rows the first boot copied written `deleted`, as on a
    ClickHouse-only deployment, so a Postgres restore that copies them again finds them
    forgotten. How many."""
    found = await _ch_mirrors_of(org, namespaces, live_only=True, ch=ch) if namespaces else {}
    if found:
        rows = [
            {"org": org, "namespace": ns, "mirror": mirror, "deleted": True}
            for mirror, ns in found.items()
        ]
        await (ch or _default_client()).insert(TABLE, rows)
    return len(found)


async def record_listing(
    org: str,
    mirror: str,
    source_id: str,
    name: str,
    started_at: datetime,
    *,
    crawl_generation: str = "",
    ch: _CHClient | None = None,
) -> None:
    """The start of a mirrored source's last complete listing, written once every list
    that listing changed is written."""
    row = {
        "org": org,
        "namespace": mirror,
        "source_id": source_id,
        "name": name,
        "started_at": started_at,
        "crawl_generation": crawl_generation,
    }
    await (ch or _default_client()).insert(LISTINGS, [row])


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


async def stale_listings(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """Each listing row of `namespaces` written again with its start at the epoch, which
    `listing_current` judges stale, so the source's mirrored reads admit nobody until its
    next complete listing: a restore brought the namespaces' copies back from a backup. The
    rows written."""
    if not namespaces:
        return 0
    client = ch or _default_client()
    within, bound = ch_params.one_of("namespace", sorted(namespaces), "namespaces")
    rows = await client.query_all(
        "/* knowledge:listings_of */ SELECT namespace, source_id, name, crawl_generation "
        f"FROM {LISTINGS} FINAL WHERE org = {{org:String}} AND {within}",
        params={"org": org, **bound},
    )
    stale = [{**r, "org": org, "started_at": _EPOCH} for r in rows]
    if stale:
        await client.insert(LISTINGS, stale)
    return len(stale)


__all__ = [
    "LISTINGS",
    "TABLE",
    "add_mirror",
    "forget_frozen",
    "forget_mirrors",
    "mirrors_of",
    "owners_of",
    "record_listing",
    "stale_listings",
]
