"""An org's deletion on the content writers' batch logs, on the real table: the count and the
delete reach the rows of the org's id in the content directory and leave another org's. The
directory is Postgres's, so its two ids are given here. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from server.core.ch import get_client
from server.erasure.store import org_scope
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


async def test_an_org_deletion_deletes_and_counts_its_own_batch_logs_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gone, kept = unique_org("batch-logs-gone"), unique_org("batch-logs-kept")
    first = uuid.uuid4().int >> 66  # ids no other run holds
    ids = {gone: first, kept: first + 1}

    async def content_org_ids(orgs: list[str]) -> dict[int, str]:
        return {ids[o]: o for o in orgs}

    monkeypatch.setattr(org_scope, "content_org_ids", content_org_ids)
    ch = get_client()
    await ch.connect()
    # Now, or the table's TTL drops the rows.
    written = datetime.now(UTC).replace(tzinfo=None)
    rows = [
        {
            "org_id": ids[org],
            "ns_id": 1,
            "writer_bucket": 0,
            "head_version": version,
            "kind": "batch",
            "prev_landed": 1,
            "payload": "{}",
            "written_at": written,
        }
        for org, version in ((gone, 1), (gone, 2), (kept, 1))
    ]
    table = org_scope.BATCH_LOGS
    names = {i: org for org, i in ids.items()}
    await ch.insert(table, rows)
    try:
        assert await org_scope.count_batch_logs(names) == {gone: 2, kept: 1}
        await org_scope.delete_orgs(table, "MergeTree", [gone], wait_s=60)
        assert await org_scope.count_batch_logs(names) == {kept: 1}
        assert await org_scope.delete_running(table) is None
    finally:
        await org_scope.delete_orgs(table, "MergeTree", [gone, kept], wait_s=60)
