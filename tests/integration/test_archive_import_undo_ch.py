"""An archive import's undo against a real ClickHouse (`loom.documents`): its count and
preview hash come from one aggregate over the live copies the job wrote under its address
prefix, equal to the hash the domain computes over the same addresses, and bounded by the
prefix's key range; its removals are counted from the tombstones written since it
started, a restored copy left out."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._archive import SOURCE_ID, imported_document
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "eng"
TAG = "source:eng-chat"
PREFIX = "slack://T0123ABCD/"
JOB = "ai_" + "d" * 24
OTHER_JOB = "ai_" + "e" * 24
AS_OF = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


def _ch() -> Any:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client

    return get_client()


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _copy(org: str, uri: str, job_id: str = JOB, **over: Any) -> dict[str, Any]:
    ns, tag = over.pop("ns", NS), over.pop("tag", TAG)
    return imported_document(org, ns, tag, uri, job_id, **over)


async def test_the_undo_count_and_hash_are_the_preview_hash_of_the_job_s_live_addresses() -> None:
    from server.core.ch import query_tag
    from server.knowledge.domain.archive_jobs import undo_values
    from server.knowledge.domain.source_controls import digest_head, preview_sha256
    from server.knowledge.store import archive_imports

    ch = _ch()
    await ch.connect()
    org = unique_org("archive-undo")
    values = undo_values(JOB, SOURCE_ID)
    head = digest_head(values, AS_OF)

    assert await archive_imports.undo_figures(org, NS, PREFIX, TAG, JOB, head) == (
        0,
        preview_sha256(values, AS_OF, []),
    )

    # Non-ASCII, an address that starts another, an upper-case one, and a page's worth.
    uris = [f"{PREFIX}C1/é", f"{PREFIX}C1/a", f"{PREFIX}C1/ab", f"{PREFIX}C1/Z"]
    uris += [f"{PREFIX}C2/{i:05d}" for i in range(2001)]
    rows = [_copy(org, uri, revision=2) for uri in uris]
    rows += [
        _copy(org, f"{PREFIX}C3/another-job", OTHER_JOB),
        _copy(org, f"{PREFIX}C3/a-person-s", actor="human:ana@acme.example.com"),
        _copy(org, f"{PREFIX}C3/another-source", tag="source:ops-chat"),
        _copy(org, f"{PREFIX}C3/another-namespace", ns="ops"),
        _copy(org, "slack://T0123ABCDE/C1/a-longer-workspace"),
        _copy(org, f"{PREFIX}C3/removed", superseded_at=_now()),
        # Live sync wrote the address again: its newest version carries no job.
        _copy(org, f"{PREFIX}C3/rewritten", version=1),
        _copy(org, f"{PREFIX}C3/rewritten", "", version=2),
    ]
    # The namespace's addresses on both sides of the prefix, the job's too.
    rows += [_copy(org, f"slack://T0000000{c}/C1/{n:04d}") for c in (0, 9) for n in range(1500)]
    await ch.insert("loom.documents", rows)

    run = uuid.uuid4().hex
    with query_tag(f"archive-undo {run}"):
        n, sha = await archive_imports.undo_figures(org, NS, PREFIX, TAG, JOB, head)
    assert n == len(uris)
    assert sha == preview_sha256(values, AS_OF, uris)
    assert sha != preview_sha256(values, AS_OF, uris[1:])
    count, _ = await archive_imports.undo_figures(org, NS, PREFIX, TAG, JOB, b"")
    assert count == len(uris)

    await ch.execute("SYSTEM FLUSH LOGS query_log")
    (read,) = await ch.query_all(
        "SELECT ProfileEvents['SelectedParts'] AS parts, ProfileEvents['SelectedMarks'] AS marks "
        "FROM system.query_log WHERE type = 'QueryFinish' "
        "AND startsWith(log_comment, {tag:String})",
        params={"tag": f"archive-undo {run}"},
    )
    # The prefix's key range bounds the read: its own granules (the table's
    # index_granularity is 64) and at most one at either edge of each part, never the
    # 3,000 addresses around it.
    in_range = sum(r["namespace"] == NS and r["source_uri"].startswith(PREFIX) for r in rows)
    assert int(read["marks"]) <= -(-in_range // 64) + 2 * int(read["parts"]), read


async def test_an_undo_counts_the_tombstones_written_since_it_started() -> None:
    from server.knowledge.store import archive_imports

    ch = _ch()
    await ch.connect()
    org = unique_org("archive-undo")
    now = _now()
    started = now - timedelta(minutes=10)
    rows = [
        # Removed since the undo started: the tombstone copies the head's actor, tag and job.
        _copy(org, f"{PREFIX}C1/removed", version=1),
        _copy(org, f"{PREFIX}C1/removed", version=2, superseded_at=now),
        # Removed before it started.
        _copy(org, f"{PREFIX}C1/earlier", version=1),
        _copy(org, f"{PREFIX}C1/earlier", version=2, superseded_at=started - timedelta(hours=1)),
        # Removed, then restored.
        _copy(org, f"{PREFIX}C1/restored", version=1),
        _copy(org, f"{PREFIX}C1/restored", version=2, superseded_at=now),
        _copy(org, f"{PREFIX}C1/restored", version=3),
        # Still live, another job's tombstone, and one outside the prefix.
        _copy(org, f"{PREFIX}C1/live"),
        _copy(org, f"{PREFIX}C1/another-job", OTHER_JOB, superseded_at=now),
        _copy(org, f"slack://T0000000/C1/{JOB}", superseded_at=now),
    ]
    await ch.insert("loom.documents", rows)

    assert await archive_imports.removed_since(org, NS, PREFIX, TAG, JOB, started) == 1
    assert await archive_imports.removed_since(org, NS, PREFIX, TAG, JOB, now) == 1
    assert await archive_imports.removed_since(org, NS, PREFIX, TAG, JOB, now + timedelta(1)) == 0
