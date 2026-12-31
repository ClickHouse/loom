"""knowledge.source.import_archive against a server: an admin's dry run records a previewing
job that inspect lists to the namespace's admins alone, a second waits for it, and a
cancel stops it; a writer is refused, another writer's upload is not found, an export
past knowledge_source_archive_max_bytes is refused with nothing written, a confirm
without the source's name or a preview starts nothing, and an admin of another namespace
reads the job's id as one that names no job. Through the real HTTP router in this
process, a copy an import wrote reads as imported with its job, inspect names who
confirmed the import, and a search finds the thread once."""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.knowledge.domain.slack_archive import MAX_ARCHIVE_PARTS, TOO_LARGE_REMEDY
from server.transport import gates
from tests.integration._archive import (
    SOURCE_ID,
    seed_chat_source,
    seed_decision,
    seed_job,
    upload_part,
)
from tests.integration._eventually import overrides_adopted_sync
from tests.integration._in_process import run
from tests.integration._mirrored_copy import document
from tests.integration._payloads import _post
from tests.integration._resources import unique_org
from tests.integration.test_catalog import served as served  # the fixture

OP = "knowledge.source.import_archive"
NAME = "eng-chat"


@dataclass(frozen=True)
class Chat:
    """A chat source in a fresh org, and tokens of its namespace at each role."""

    base: str
    org: str
    ns: str
    admin: str
    writer: str
    viewer: str

    def call(self, token: str, op: str = OP, **body: Any) -> httpx.Response:
        return _post(
            self.base, token, op, {"org": self.org, "namespace": self.ns, "name": NAME, **body}
        )

    def upload(self, token: str) -> str:
        return upload_part(self.base, token, self.org, self.ns, os.urandom(64))

    def jobs(self, token: str) -> list[dict[str, Any]]:
        r = self.call(token, "knowledge.source.inspect")
        assert r.status_code == 200, r.text[:300]
        return list(r.json()["archive_imports"])


@pytest.fixture
def chat(control_plane_url: str, mint_test_token: Any) -> Chat:
    org, ns = unique_org("archive-import"), f"chat-{uuid.uuid4().hex[:6]}"
    run(lambda: seed_chat_source(org, ns, NAME))

    def token(role: str) -> str:
        subject = f"archive-{role}-{uuid.uuid4().hex[:6]}"
        return mint_test_token(org=org, namespaces=[ns], roles=[role], subject=subject)

    return Chat(control_plane_url, org, ns, token("admin"), token("writer"), token("viewer"))


def _detail(r: httpx.Response) -> dict[str, Any]:
    return dict(r.json()["detail"])


def test_a_dry_run_records_a_job_its_admins_see_and_a_second_waits(chat: Chat) -> None:
    """Fails when a dry run writes no previewing job, when inspect shows a job to a viewer,
    or when a source takes a second job while one is open."""
    probe = chat.call(chat.admin, dry_run=True)
    assert probe.status_code == 422, probe.text[:300]
    assert _detail(probe)["code"] == "MODE_REQUIRED"
    assert _detail(probe)["max_parts"] == MAX_ARCHIVE_PARTS and _detail(probe)["max_bytes"] > 0

    parts = [chat.upload(chat.admin), chat.upload(chat.admin)]
    r = chat.call(chat.admin, dry_run=True, upload_ids=parts, channels=["C0123ABCD"])
    assert r.status_code == 200, r.text[:300]
    job = r.json()["job"]
    assert re.fullmatch(r"ai_[0-9a-f]{24}", job["job_id"]) and job["state"] == "previewing"
    assert job["requested_by"] and not job["cancelled_by"]

    (listed,) = chat.jobs(chat.admin)
    assert (listed["job_id"], listed["state"]) == (job["job_id"], "previewing")
    assert chat.jobs(chat.viewer) == []

    again = chat.call(chat.admin, dry_run=True, upload_ids=[chat.upload(chat.admin)])
    assert again.status_code == 409, again.text[:300]
    assert _detail(again)["code"] == "IMPORT_IN_PROGRESS"
    assert (_detail(again)["job_id"], _detail(again)["state"]) == (job["job_id"], "previewing")

    stop = chat.call(chat.admin, cancel_job=job["job_id"])
    assert stop.status_code == 200, stop.text[:300]
    assert stop.json()["job"]["state"] == "cancelling" and stop.json()["job"]["cancelled_by"]
    (listed,) = chat.jobs(chat.admin)
    assert listed["state"] == "cancelling"
    # A cancelling job still holds the source until the worker ends it.
    third = chat.call(chat.admin, dry_run=True, upload_ids=[chat.upload(chat.admin)])
    assert third.status_code == 409 and _detail(third)["message"].endswith("wait for it to end")


def test_a_writer_is_refused_and_another_writer_s_upload_is_not_found(chat: Chat) -> None:
    """Fails when a writer records a job, or when an admin's dry run takes a part another
    writer uploaded or answers it otherwise than an id that does not exist."""
    theirs = chat.upload(chat.writer)
    refused = chat.call(chat.writer, dry_run=True, upload_ids=[theirs])
    assert refused.status_code == 403, refused.text[:300]
    assert _detail(refused)["code"] == gates.ROLE_REFUSAL_CODE

    taken = chat.call(chat.admin, dry_run=True, upload_ids=[theirs])
    absent = chat.call(chat.admin, dry_run=True, upload_ids=[str(uuid.uuid4())])
    assert taken.status_code == absent.status_code == 404, taken.text[:300]
    assert _detail(taken) == _detail(absent)
    assert _detail(taken)["message"] == "no upload of this id in the namespace"
    assert chat.jobs(chat.admin) == []


def test_a_confirm_without_the_name_or_a_preview_starts_nothing(chat: Chat) -> None:
    """Fails when a confirm that names another source, or sends a hash no preview of the
    source holds, writes a decision or answers otherwise than its refusal."""
    unnamed = chat.call(chat.admin, confirm="ops-chat", preview_sha256="ab" * 32)
    assert unnamed.status_code == 422, unnamed.text[:300]
    assert _detail(unnamed)["code"] == "CONFIRM_REQUIRED"

    stale = chat.call(chat.admin, confirm=NAME, preview_sha256="ab" * 32)
    assert stale.status_code == 409, stale.text[:300]
    assert _detail(stale)["reason"] == "preview_stale" and "job" not in _detail(stale)

    refused = chat.call(chat.writer, confirm=NAME, preview_sha256="ab" * 32)
    assert refused.status_code == 403, refused.text[:300]
    assert chat.jobs(chat.admin) == []


def test_an_admin_of_another_namespace_reads_a_job_id_as_unknown(
    chat: Chat, mint_test_token: Any
) -> None:
    """Fails when an undo or a cancel sent in another namespace, to a source of the same
    name, reads the job, or answers its id apart from one that names no job."""
    r = chat.call(chat.admin, dry_run=True, upload_ids=[chat.upload(chat.admin)])
    assert r.status_code == 200, r.text[:300]
    job_id = r.json()["job"]["job_id"]
    other = f"chat-{uuid.uuid4().hex[:6]}"
    run(lambda: seed_chat_source(chat.org, other, NAME))
    subject = f"archive-admin-{uuid.uuid4().hex[:6]}"
    admin = mint_test_token(org=chat.org, namespaces=[other], roles=["admin"], subject=subject)
    unknown = "ai_" + "0" * 24

    def missing(job: str, **body: Any) -> dict[str, Any]:
        """The 404 for `job` in the other namespace, its id written out of the message."""
        sent = {"org": chat.org, "namespace": other, "name": NAME, **body}
        r = _post(chat.base, admin, OP, sent)
        assert r.status_code == 404, r.text[:300]
        detail = _detail(r)
        return {**detail, "message": detail["message"].replace(job, "<id>")}

    for mode in ({"dry_run": True}, {"confirm": NAME, "preview_sha256": "ab" * 32}):
        assert missing(job_id, undo_job=job_id, **mode) == missing(
            unknown, undo_job=unknown, **mode
        )
    assert missing(job_id, cancel_job=job_id) == missing(unknown, cancel_job=unknown)
    (listed,) = chat.jobs(chat.admin)
    assert (listed["job_id"], listed["cancelled_by"], listed["undo"]) == (job_id, "", None)


@pytest.fixture
def max_bytes(control_plane_url: str) -> Iterator[None]:
    """knowledge_source_archive_max_bytes at 10 on every process; cleared afterwards."""
    token = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    name = "knowledge_source_archive_max_bytes"
    with httpx.Client(base_url=control_plane_url, timeout=10.0, headers=headers) as c:
        r = c.post("/v1/admin/settings.set", json={"name": name, "value": 10})
        assert r.status_code == 200, r.text[:300]
        overrides_adopted_sync()
        try:
            yield
        finally:
            r = c.post("/v1/admin/settings.set", json={"name": name, "clear": True})
            assert r.status_code == 200, r.text[:300]
            overrides_adopted_sync()


def test_an_export_past_the_limit_is_refused_with_nothing_written(
    chat: Chat, max_bytes: None
) -> None:
    """Fails when an export past knowledge_source_archive_max_bytes records a job, or when
    the refusal does not say what to do about it."""
    r = chat.call(chat.admin, dry_run=True, upload_ids=[chat.upload(chat.admin)])

    assert r.status_code == 422, r.text[:300]
    detail = _detail(r)
    assert (detail["code"], detail["archive_bytes"], detail["max_bytes"]) == (
        "ARCHIVE_TOO_LARGE",
        64,
        10,
    )
    assert detail["message"].endswith(TOO_LARGE_REMEDY)
    assert chat.jobs(chat.admin) == []


async def test_a_copy_an_import_wrote_reads_as_imported_and_is_found_once(
    served: Any, mint_test_token: Any
) -> None:
    """Fails when a copy an archive import wrote answers another class or no job, when
    inspect does not name the principal who confirmed the import, or when a search finds
    the thread at more than its one address."""
    from server.knowledge.domain import slack as slack_domain
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR

    org, ns = unique_org("archive-copy"), "eng"
    await seed_chat_source(org, ns, NAME, source_id=SOURCE_ID)
    at = datetime.now(UTC).replace(microsecond=0)
    job_id = await seed_job(org, ns, NAME, state="done", changed_at=at)
    confirmer = "human:ana@example.com"
    for kind in ("preview", "confirm"):
        await seed_decision(org, ns, NAME, job_id, kind, by=confirmer, created_at=at)
    uri = slack_domain.thread_address("T0123ABCD", "C0123ABCD", "1709283600.000100")
    text = "harbour crane maintenance plan agreed in the archived thread"
    await document(
        org,
        ns,
        uri,
        text,
        title="#design · thread",
        tags=(f"source:{NAME}",),
        actor=SYNC_WORKER_ACTOR,
        metadata={"source_import_job": job_id, "source_item_type": "slack_thread"},
        source_class="imported",
    )
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="admin@example.com")

    async def call(op: str, **body: Any) -> dict[str, Any]:
        r = await served.post(
            f"/v1/{op}",
            json={"org": org, "namespace": ns, **body},
            headers={"Authorization": f"Bearer {admin}"},
            timeout=60.0,
        )
        assert r.status_code == 200, r.text[:500]
        return dict(r.json())

    found = await call("knowledge.search", query=text, namespace_scope="this", rerank="none")
    assert [(h["source_uri"], h["source_class"]) for h in found["results"]] == [(uri, "imported")]
    got = await call("knowledge.get", source_uri=uri)
    assert got["found"] and got["metadata"]["source_import_job"] == job_id
    (job,) = (await call("knowledge.source.inspect", name=NAME))["archive_imports"]
    assert (job["job_id"], job["state"], job["confirmed_by"]) == (job_id, "done", confirmer)
