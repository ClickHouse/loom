"""A connected source's pass leaves to a central copy of the same upstream tenant the items
that copy admits the owner to, decided against a real ClickHouse with no request auth
bound, as the sync worker runs it: of 1,200 listed pages, the 1,000 a collection-wide
central source holds are covered while the owner's own grant reads its namespace, and
none once that grant is revoked. A per-item central copy covers a page its list names
the owner on once the owner's grant reads its namespace, and none its list shares with a
group or a domain. An observed central copy covers the owner's pages only once they
present to it with a complete listing within the bound, and an observed source's own pass
is covered by a collection-wide copy of its tenant in its own collection alone. The
registry rows, the copies, the presenter sets and rows, the listing and the grants are
written straight into the server's ClickHouse."""

from __future__ import annotations

import hashlib
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import pg
from tests.integration._resources import unique_org
from tests.integration._stores import stores

pytestmark = pytest.mark.skipif(
    pg.enabled(),
    reason="writes the registry, the copies and the grants to ClickHouse, which the Postgres "
    "authority does not read for them",
)

OWNER = "ada@example.com"
PAGES = 1_200
CENTRAL = 1_000
BASE = "https://www.notion.so/acme/page-"


def _copy(org: str, namespace: str, uri: str, tag: str, access_json: str = "") -> dict[str, Any]:
    """A live copy's row as a sync writes it, with the fields a covering decision reads."""
    return {
        "org": org,
        "namespace": namespace,
        "source_uri": uri,
        "doc_id": str(uuid.uuid4()),
        "content": "page",
        "title": uri.rsplit("/", 1)[-1],
        "metadata": "{}",
        "content_sha256": hashlib.sha256(uri.encode()).hexdigest(),
        "tags": [tag],
        "version": 10,
        "revision": 0,
        "superseded_at": None,
        "ingested_at": datetime.now(UTC).replace(microsecond=0),
        "access_json": access_json,
    }


async def _grant(org: str, namespace: str, *, revoked: bool) -> None:
    from server.core import ttl_cache
    from server.core.ch import get_client

    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    row = {
        "org": org,
        "namespace": namespace,
        "subject": OWNER,
        "role": "viewer",
        "status": "active",
        "granted_at": now,
        "granted_by": "it",
        "revoked_at": now if revoked else None,
        "version": time.time_ns(),
    }
    await get_client().insert(
        "loom.namespace_grants", [row], settings={"async_insert": 0, "wait_for_async_insert": 1}
    )
    ttl_cache.clear_all()  # as after the seconds a server keeps a grant


def _sources(org: str, tenant: str) -> tuple[Any, Any]:
    from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource

    person = KnowledgeSource(
        org,
        f"ada-{uuid.uuid4().hex[:6]}",
        "pages",
        "notion",
        str(uuid.uuid4()),
        access=MIRRORED_ACCESS,
        credential_mode="connected",
        owner_subject=OWNER,
    )
    central = KnowledgeSource(
        org, f"eng-{uuid.uuid4().hex[:6]}", "wiki", "notion", str(uuid.uuid4()), tenant_key=tenant
    )
    return person, central


async def test_a_pass_covers_what_a_central_copy_the_owner_reads_holds_and_none_once_revoked() -> (
    None
):
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth.context import current_auth
    from server.core.ch import get_client
    from server.knowledge.app import source_covering
    from server.knowledge.domain.sources import mirror_uri
    from server.knowledge.store import sources as source_store

    org = unique_org("covering")
    tenant = f"notion:ws-{uuid.uuid4().hex[:8]}"
    person, central = _sources(org, tenant)
    addresses = [f"{BASE}{i}" for i in range(PAGES)]
    async with stores():
        assert current_auth() is None  # the pass binds no request auth
        await source_store.insert_source(person)
        await source_store.insert_source(central)
        rows = [_copy(org, central.namespace, a, "source:wiki") for a in addresses[:CENTRAL]]
        await get_client().insert("loom.documents", rows)
        await _grant(org, central.namespace, revoked=False)
        cover = await source_covering.cover_for(person, {"tenant_key": tenant})
        assert cover is not None
        uris = [mirror_uri(a, person.source_id) for a in addresses]
        await cover.prefetch(uris)
        covered = [uri for uri in uris if await cover.covers(uri)]
        assert covered == uris[:CENTRAL]
        # Revoked, the owner's grant reads nothing of the central namespace.
        await _grant(org, central.namespace, revoked=True)
        cover = await source_covering.cover_for(person, {"tenant_key": tenant})
        assert cover is not None
        await cover.prefetch(uris)
        assert not [uri for uri in uris if await cover.covers(uri)]


async def test_a_per_item_copy_covers_only_a_page_its_list_names_an_owner_who_reads_it() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    import dataclasses

    from server.core.ch import get_client
    from server.core.naming import new_mirror_name
    from server.knowledge.app import source_covering
    from server.knowledge.domain import access_list
    from server.knowledge.domain.sources import MIRRORED_ACCESS, mirror_uri
    from server.knowledge.store import mirrors
    from server.knowledge.store import sources as source_store

    org = unique_org("covering-items")
    tenant = f"linear:org-{uuid.uuid4().hex[:8]}"
    person, central = _sources(org, tenant)
    person = dataclasses.replace(person, kind="linear")
    central = dataclasses.replace(central, kind="linear", access=MIRRORED_ACCESS)
    mirror = new_mirror_name()
    lists = {
        "named": access_list.AccessList(emails=(OWNER,)),
        "group": access_list.AccessList(groups=("support@example.com",)),
        "domain": access_list.AccessList(domains=("example.com",)),
    }
    base = "https://linear.app/acme/document/"
    async with stores():
        ch = get_client()
        await source_store.insert_source(person)
        await source_store.insert_source(central)
        await mirrors.add_mirror(org, central.namespace, mirror)
        now = datetime.now(UTC).replace(microsecond=0)
        await mirrors.record_listing(org, mirror, central.source_id, central.name, now)
        rows = [
            _copy(
                org,
                mirror,
                mirror_uri(base + name, central.source_id),
                "source-id:" + central.source_id,
                access_list.to_json(access),
            )
            for name, access in lists.items()
        ]
        await ch.insert("loom.documents", rows)

        async def decided() -> dict[str, bool]:
            cover = await source_covering.cover_for(person, {"tenant_key": tenant})
            assert cover is not None
            return {
                name: await cover.covers(mirror_uri(base + name, person.source_id))
                for name in lists
            }

        # Named on the list, but no grant reads the namespace: a reader of none of its copies.
        assert await decided() == {"named": False, "group": False, "domain": False}
        await _grant(org, central.namespace, revoked=False)
        assert await decided() == {"named": True, "group": False, "domain": False}


async def test_an_observed_copy_covers_for_its_owner_once_they_present_with_a_fresh_listing() -> (
    None
):
    """Of 1,200 pages the owner lists, the 1,000 an observed central source holds under a
    presenter set naming the owner are covered by none while the owner does not present,
    nor while their first listing is in progress, and all once it completed within the
    bound."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    import dataclasses

    from server.core.ch import get_client
    from server.core.naming import new_mirror_name
    from server.knowledge.app import source_covering
    from server.knowledge.domain import access_list, observed
    from server.knowledge.domain.sources import OBSERVED_ACCESS, mirror_uri, source_id_tag
    from server.knowledge.store import mirrors
    from server.knowledge.store import presenters as presenter_store
    from server.knowledge.store import sources as source_store
    from tests.integration._observed_copy import time_version

    org = unique_org("covering-observed")
    tenant = f"notion:ws-{uuid.uuid4().hex[:8]}"
    person, central = _sources(org, tenant)
    central = dataclasses.replace(central, access=OBSERVED_ACCESS)
    mirror = new_mirror_name()
    members = [OWNER, "zoe@example.com"]
    named = access_list.to_json(
        access_list.AccessList(presenters=observed.presenter_set_id(members))
    )
    addresses = [f"{BASE}{i}" for i in range(PAGES)]
    uris = [mirror_uri(a, person.source_id) for a in addresses]

    async def covered() -> list[str]:
        cover = await source_covering.cover_for(person, {"tenant_key": tenant})
        assert cover is not None
        await cover.prefetch(uris)
        return [uri for uri in uris if await cover.covers(uri)]

    async with stores():
        await source_store.insert_source(person)
        await source_store.insert_source(central)
        await mirrors.add_mirror(org, central.namespace, mirror)
        await _grant(org, central.namespace, revoked=False)
        now = datetime.now(UTC)
        await presenter_store.write_sets(
            org, mirror, {observed.presenter_set_id(members): members}, at=now
        )
        tag = source_id_tag(central.source_id)
        rows = [
            _copy(org, mirror, mirror_uri(a, central.source_id), tag, named)
            for a in addresses[:CENTRAL]
        ]
        await get_client().insert("loom.documents", rows)
        assert await covered() == []
        row = presenter_store.presenter_row(
            org,
            central.namespace,
            central.source_id,
            OWNER,
            connection_id=f"conn-{uuid.uuid4().hex[:8]}",
            consented_at=now - timedelta(days=1),
            notice_version=observed.NOTICE_VERSION,
            version=time_version(now),
        )
        await presenter_store.write([row])
        assert await covered() == []
        listed = dataclasses.replace(
            row,
            first_listing_state=observed.FirstListingState.COMPLETE,
            complete_pass="pass-1",
            last_complete_listing_at=now - timedelta(minutes=1),
            version=time_version(now) + 1,
        )
        await presenter_store.write([listed])
        assert await covered() == uris[:CENTRAL]


async def test_an_observed_pass_is_covered_by_a_collection_wide_copy_in_its_collection() -> None:
    """An observed source's pass decides covered every address a collection-wide source
    of its tenant in its own collection holds, whose readers include each of its
    presenters; one of the same tenant in another collection covers nothing."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client
    from server.knowledge.app import source_covering
    from server.knowledge.domain.sources import OBSERVED_ACCESS, KnowledgeSource, mirror_uri
    from server.knowledge.store import sources as source_store

    org = unique_org("covering-watched")
    tenant = f"notion:ws-{uuid.uuid4().hex[:8]}"
    here, there = f"eng-{uuid.uuid4().hex[:6]}", f"ops-{uuid.uuid4().hex[:6]}"
    watched = KnowledgeSource(
        org,
        here,
        "team-wiki",
        "notion",
        str(uuid.uuid4()),
        access=OBSERVED_ACCESS,
        tenant_key=tenant,
    )
    wide = KnowledgeSource(org, here, "wiki", "notion", str(uuid.uuid4()), tenant_key=tenant)
    away = KnowledgeSource(org, there, "wiki", "notion", str(uuid.uuid4()), tenant_key=tenant)
    addresses = [f"{BASE}{i}" for i in range(10)]
    uris = [mirror_uri(a, watched.source_id) for a in addresses]
    async with stores():
        for src in (watched, wide, away):
            await source_store.insert_source(src)
        rows = [_copy(org, here, a, "source:wiki") for a in addresses[:6]]
        rows += [_copy(org, there, a, "source:wiki") for a in addresses[6:]]
        await get_client().insert("loom.documents", rows)
        cover = await source_covering.cover_for(watched, {})
        assert cover is not None
        await cover.prefetch(uris)
        covered = [uri for uri in uris if await cover.covers(uri)]
    assert covered == uris[:6]
