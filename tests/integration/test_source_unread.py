"""The unread sample of a document source's full listing against a real ClickHouse
(`server.knowledge.store.source_unread`): rows read back by listing within their org and
namespaces, a listing recorded again keeps one row an address, the read of the copies past
the permission lag (the first by address, and how many past the limit), and the namespace
erasure. What a caller is shown of them is `tests/unit/test_source_unread_view.py`'s."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tests.integration._resources import unique_org


async def test_unread_rows_read_back_by_listing_and_leave_with_the_namespace() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client, set_query_tag
    from server.core.datetimes import as_aware_utc
    from server.knowledge.domain.access_list import AccessList, to_json
    from server.knowledge.domain.source_unread import Entry
    from server.knowledge.domain.sources import KnowledgeSource, source_id_tag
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
    shared = Entry("excluded", "https://docs.example.com/a", item_key="channel:C1", rule_id="r-1")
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
        assert [(r["rule_id"], r["item_key"]) for r in both] == [("r-1", "channel:C1"), ("", "")]
        # The instant written, read back as the client reads a DateTime64 (naive UTC).
        assert [as_aware_utc(r["seen_at"]) for r in both] == [now, now]
        # One namespace, another org or another listing reads only its own rows.
        assert len(await store.read_listing(org, [ns], src.source_id, "pass-1")) == 1
        assert await store.read_listing(other_org, [ns, mirror], src.source_id, "pass-1") == []
        assert len(await store.read_listing(org, [ns], src.source_id, "pass-0")) == 1
        # A listing recorded again keeps one row an address.
        await store.insert([store.unread_row(src, "pass-1", shared, namespace=ns, at=now)])
        assert len(await store.read_listing(org, [ns], src.source_id, "pass-1")) == 1
        # The source's live copies whose access list was read before the cutoff, the
        # first by address within the limit and how many in all; a list read since and
        # another source's copy are not counted, and a source with no copy has none.
        tag = source_id_tag(src.source_id)
        read_long_ago, read_now = (now - timedelta(days=2)).isoformat(), now.isoformat()

        def copy(uri: str, checked_at: str, owner: str = tag) -> dict[str, object]:
            access = AccessList(unread=False, emails=("ana@example.com",), checked_at=checked_at)
            return {
                "org": org,
                "namespace": mirror,
                "source_uri": uri,
                "doc_id": str(uuid.uuid4()),
                "access_json": to_json(access),
                "tags": [owner],
                "version": 1,
            }

        other_tag = source_id_tag(str(uuid.uuid4()))
        await ch.insert(
            "loom.documents",
            [
                copy("gdrive:b", read_long_ago),
                copy("gdrive:a", read_long_ago),
                copy("gdrive:c", read_now),
                copy("gdrive:d", read_long_ago, other_tag),
            ],
        )
        cutoff = now - timedelta(days=1)
        assert await store.stale_copies(org, mirror, tag, cutoff=cutoff, limit=1) == (
            ["gdrive:a"],
            2,
        )
        assert await store.stale_copies(org, mirror, tag, cutoff=cutoff) == (
            ["gdrive:a", "gdrive:b"],
            2,
        )
        unknown = source_id_tag(str(uuid.uuid4()))
        assert await store.stale_copies(org, mirror, unknown, cutoff=cutoff) == ([], 0)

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
