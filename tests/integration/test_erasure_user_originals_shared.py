"""A user's erasure spares the originals another writer still needs, on a real
ClickHouse: two users of one namespace share content-addressed originals (the
same file uploaded twice, the same artifact extracted from it), and erasing the
first leaves the bytes the second's live document, unexpired upload and open
ingest job hold: the job names the file it was uploaded with, the transcript it
reads and the artifact it stored.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")


def _own(ch_client: Any, org: str, uid: str) -> set[str]:
    from server.core import pg
    from server.erasure.store import steps_memory

    # The ClickHouse authority's statement: there the uploads are ClickHouse's.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pg, "enabled", lambda: False)
        sql, _ = steps_memory._users_own_originals()
    rows = ch_client.query(sql, parameters={"org": org, "uid": uid}).result_rows
    return {str(sha) for _ns, sha in rows}


def test_an_original_another_user_still_holds_is_not_the_erased_users(ch_client: Any) -> None:
    org, ns = unique_org("erase-shared"), "docs"
    shared_doc, shared_upload, shared_job, alone = (f"{i:064x}" for i in (1, 2, 3, 4))
    read_by_job, stored_by_job, read_by_ended, stored_by_ended = (f"{i:064x}" for i in (5, 6, 7, 8))
    of_open_job = (shared_job, read_by_job, stored_by_job)
    of_ended_job = (f"{9:064x}", read_by_ended, stored_by_ended)
    now = datetime.now(UTC)  # aware: the client reads a naive value as local time
    # The erased user uploaded every original but the file of the ended job.
    uploaded = (shared_doc, shared_upload, alone, *of_open_job, read_by_ended, stored_by_ended)
    ch_client.insert(
        "loom.blob_uploads",
        [[org, ns, sha, "a", now] for sha in uploaded],
        column_names=["org", "namespace", "sha256", "user_id", "created_at"],
    )
    # Another user's live document names the first as its artifact, their unexpired
    # upload holds the second, and their open job names the third as its file and two
    # more as its transcript and its artifact. Their ended job names none.
    ch_client.insert(
        "loom.documents",
        [[org, ns, "repo://b", str(uuid.uuid4()), "b", shared_doc, 1, now]],
        column_names=[
            "org",
            "namespace",
            "source_uri",
            "doc_id",
            "user_id",
            "artifact_sha256",
            "version",
            "ingested_at",
        ],
    )
    ch_client.insert(
        "loom.knowledge_uploads",
        [[org, ns, uuid.uuid4(), shared_upload, 1, "b", now + timedelta(hours=1)]],
        column_names=["org", "namespace", "upload_id", "sha256", "size", "user_id", "expires_at"],
    )
    ch_client.insert(
        "loom.knowledge_ingestions",
        [
            [org, ns, uuid.uuid4(), "repo://c", uuid.uuid4(), *of_open_job, "processing", "b", 1],
            [org, ns, uuid.uuid4(), "repo://d", uuid.uuid4(), *of_ended_job, "ready", "b", 1],
        ],
        column_names=[
            "org",
            "namespace",
            "ingestion_id",
            "source_uri",
            "upload_id",
            "sha256",
            "transcript_sha256",
            "artifact_sha256",
            "state",
            "user_id",
            "version",
        ],
    )
    assert _own(ch_client, org, "a") == {alone, read_by_ended, stored_by_ended}
