"""The removal paths select a chat source's imported copies as they select its live ones,
against a real ClickHouse (docs/architecture/document-sources.md, "Archive import"): an
imported thread and a live channel-day of one source, each the sync worker's under the
source's tag at a chat address, are both paged by the retention sweep past its cut-off
and both read back by a turn's read of every copy, the imported one with its job. Under
the Postgres authority, both are owed under the channel's prefix while their publication
waits, which holds a channel's removal back as it holds back a live copy's."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, source_tag
from tests.integration._archive import imported_document
from tests.integration._resources import unique_org
from tests.integration.test_knowledge_pg_heads import _seed_delivery
from tests.integration.test_knowledge_pg_heads import pg_conn as pg_conn  # the fixture

pytestmark = pytest.mark.asyncio

NS = "eng"
SRC = "eng-chat"
TAG = source_tag(SRC)
TEAM, CHANNEL = "T0123ABCD", "C0123ABCD"
JOB = "ai_" + "b" * 24
AT = datetime(2026, 3, 1, 9, tzinfo=UTC)
IMPORTED = slack_domain.thread_address(TEAM, CHANNEL, slack_domain.ts_of(AT))
LIVE = slack_domain.day_address(TEAM, CHANNEL, (AT + timedelta(days=1)).date())


def _ch() -> Any:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client

    return get_client()


def _metadata(item_type: str, at: datetime, job: str = "") -> dict[str, str]:
    """A chat copy's metadata as the sync writes it: its type and item time, and the
    archive import job only on a copy an import wrote."""
    return {
        "source_item_type": item_type,
        "source_modified_at": at.isoformat(),
        **({"source_import_job": job} if job else {}),
    }


async def _seed(org: str) -> None:
    """The source's imported thread and its live channel-day."""
    rows = []
    for uri, item_type, at, job in (
        (IMPORTED, "slack_thread", AT, JOB),
        (LIVE, "slack_channel_day", AT + timedelta(days=1), ""),
    ):
        row = imported_document(org, NS, TAG, uri, job)
        rows.append({**row, "metadata": json.dumps(_metadata(item_type, at, job))})
    await _ch().insert("loom.documents", rows)


async def test_the_retention_sweep_pages_an_imported_copy_with_the_live_ones() -> None:
    from server.knowledge.store import source_governance

    await _ch().connect()
    org = unique_org("archive-governance")
    await _seed(org)
    page = await source_governance.retention_page(
        org,
        NS,
        TAG,
        SRC,
        types=["slack_thread", "slack_channel_day"],
        cutoff=AT + timedelta(days=30),
        after=(datetime(1970, 1, 1, tzinfo=UTC), ""),
        limit=10,
    )
    assert [(i.uri, i.item_type) for i in page] == [
        (IMPORTED, "slack_thread"),
        (LIVE, "slack_channel_day"),
    ]


async def test_a_turn_s_read_of_every_copy_answers_the_imported_one_with_its_job() -> None:
    from server.knowledge.store import sources

    await _ch().connect()
    org = unique_org("archive-governance")
    await _seed(org)
    copies = await sources.every_copy(org, NS, TAG)
    assert sorted((c["source_uri"], c["import_job"]) for c in copies) == sorted(
        [(IMPORTED, JOB), (LIVE, "")]
    )


async def test_an_imported_copy_owed_its_publication_is_owed_under_the_channel(
    pg_conn: Any,
) -> None:
    from server.knowledge.store import documents

    org = unique_org("archive-governance")
    for uri, job in ((IMPORTED, JOB), (LIVE, "")):
        row = {"source_uri": uri, "actor": SYNC_WORKER_ACTOR, "content": "text"}
        if job:
            row["metadata"] = json.dumps({"source_import_job": job})
        await pg_conn.execute(
            "INSERT INTO loom.knowledge_heads "
            "(org, namespace, source_uri, version, revision, deleted, user_id, row) "
            "VALUES ($1, $2, $3, 1, 1, false, '-', $4::text::jsonb)",
            org,
            NS,
            uri,
            json.dumps(row),
        )
        await _seed_delivery(pg_conn, org, NS, uri, 1)
    prefix = slack_domain.channel_prefix(TEAM, CHANNEL)
    owed = await documents.copies_owed(org, NS, prefix, SYNC_WORKER_ACTOR, "", 10)
    assert owed == sorted([IMPORTED, LIVE])
