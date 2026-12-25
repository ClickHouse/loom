"""The unread sample of a document source's full listing against a real ClickHouse
(`server.knowledge.store.source_unread`): rows read back by listing within their org and
namespaces, a listing recorded again keeps one row an address, the read of the copies past
the permission lag on a source with none, and the namespace erasure. What a caller is shown
of them is `tests/unit/test_source_unread_view.py`'s."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tests.integration._resources import unique_org


async def test_unread_rows_read_back_by_listing_and_leave_with_the_namespace() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client, set_query_tag
    from server.knowledge.domain.source_unread import Entry
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import source_unread as store

    ch = get_client()
    set_query_tag("test.source_unread")
    org, other_org = unique_org("source-unread"), unique_org("other-source-unread")
    ns = f"team-{uuid.uuid4().hex[:6]}"
    mirror = f"acl-{uuid.uuid4().hex[:24]}"
    src = KnowledgeSource(
        org=org, namespace=ns, name="wiki", kind="gdrive", source_id=str(uuid.uuid4())
    )
    now = datetime.now(UTC).replace(microsecond=0)
    shared = Entry("excluded", "https://docs.example.com/a", rule_id="r-1")
    private = Entry("too_large", "https://docs.example.com/b", item_private=True)
    rows = [
        store.unread_row(src, "pass-1", shared, namespace=ns, at=now),
        store.unread_row(src, "pass-1", private, namespace=mirror, at=now),
        store.unread_row(src, "pass-0", shared, namespace=ns, at=now - timedelta(days=1)),
    ]
    try:
        await ch.connect()
        await store.insert(rows)
        both = await store.read_listing(org, [ns, mirror], src.source_id, "pass-1")
        assert [(r["namespace"], r["reason"], r["address"], r["item_private"]) for r in both] == [
            (ns, "excluded", shared.address, False),
            (mirror, "too_large", private.address, True),
        ]
        assert [r["rule_id"] for r in both] == ["r-1", ""]
        # One namespace, another org or another listing reads only its own rows.
        assert len(await store.read_listing(org, [ns], src.source_id, "pass-1")) == 1
        assert await store.read_listing(other_org, [ns, mirror], src.source_id, "pass-1") == []
        assert len(await store.read_listing(org, [ns], src.source_id, "pass-0")) == 1
        # A listing recorded again keeps one row an address.
        await store.insert([store.unread_row(src, "pass-1", shared, namespace=ns, at=now)])
        assert len(await store.read_listing(org, [ns], src.source_id, "pass-1")) == 1
        # A source with no copy in the mirror has none past the lag.
        stale = await store.stale_copies(org, mirror, f"source_id:{src.source_id}", cutoff=now)
        assert stale == ([], 0)

        # The namespace erasure, its mirror in scope, deletes them all, and no other org's.
        other = KnowledgeSource(
            org=other_org, namespace=ns, name="wiki", kind="gdrive", source_id=src.source_id
        )
        await store.insert([store.unread_row(other, "pass-1", shared, namespace=ns, at=now)])
        await store.delete_namespaces(org, [ns, mirror])
        left = await ch.query_all(
            "SELECT count() AS n FROM loom.knowledge_source_unread WHERE org = {org:String}",
            {"org": org},
        )
        assert left == [{"n": 0}]
        assert len(await store.read_listing(other_org, [ns], src.source_id, "pass-1")) == 1
        await store.delete_namespaces(other_org, [ns])
    finally:
        await ch.disconnect()
