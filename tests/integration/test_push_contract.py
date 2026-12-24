"""A push source on a running server: the owner's service holds the token of the subject
the source is assigned to and runs `PushSession`s against it. A full session stores the
documents it sends, and a later full session retires each copy it neither sends nor
keeps; an incremental session adds documents and retires none. A claim that names a
source the token cannot write answers `none`, as for a source that does not exist, and
an owner webhook that names no webhook taking `source.erasure_notice` is refused."""

from __future__ import annotations

from typing import Any

from loom import Agent
from loom.push_session import PUSH_PROFILE_DIGEST, PushDocument, PushSession

from tests.integration._resources import unique_org
from tests.integration.test_source_worker_turn_ch import (
    HOME,
    HOST,
    WORKER,
    _assign_notes,
    _post,
)

OTHER = "fleet-other"
PUSH = {
    "reader": "push",
    "profile_digest": PUSH_PROFILE_DIGEST,
    "selection": "listed",
    "items": [{"id": "*"}],
}


def _owner(
    base: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any, label: str
) -> tuple[str, str]:
    """A fresh org whose home holds the push source `notes` assigned to the worker
    subject: the org and the subject's token, a writer of the home alone."""
    org = worker_source_org(unique_org(label))
    _assign_notes(base, mint_test_token, ch_client, org, WORKER, HOME, **PUSH)
    return org, mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)


def _page(document_id: str, revision: str = "r1") -> PushDocument:
    return {
        "id": document_id,
        "title": f"Rota {document_id}",
        "text": f"# Rota {document_id}\n\nThe tide bell of {document_id} rings at noon.",
        "revision": revision,
        "mime_type": "text/markdown",
    }


async def test_full_sessions_replace_the_set_and_an_incremental_one_retires_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a full session does not store what it sends, when a later full session
    does not retire the copy it left out or sends again a document stored at its
    revision, or when an incremental session retires a copy."""
    org, token = _owner(control_plane_url, mint_test_token, ch_client, worker_source_org, "push")
    async with Agent(
        org=org, namespace=HOME, agent="scout", base_url=control_plane_url, api_key=token
    ) as agent:
        async with PushSession(agent, namespace=HOME, source="notes", full=True) as push:
            for document_id in ("page-a", "page-b", "page-c"):
                await push.put(_page(document_id))
            first = await push.finish()
        assert (first.status, first.written, first.retired, first.refused) == ("ok", 3, 0, {})

        async with PushSession(agent, namespace=HOME, source="notes", full=True) as push:
            await push.put(_page("page-a"))
            await push.keep(["page-b"])
            second = await push.finish()
        assert (second.status, second.written, second.unchanged, second.retired) == (
            "ok",
            0,
            2,
            1,
        )

        async with PushSession(agent, namespace=HOME, source="notes") as push:
            await push.put(_page("page-d"))
            third = await push.finish()
        assert (third.status, third.written, third.retired) == ("ok", 1, 0)


def test_a_claim_naming_a_source_the_token_cannot_write_answers_none(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a claim that names a source assigned to the caller's subject in a
    namespace its token does not reach takes the turn or is refused in a way that tells
    the source exists, or when a claim naming the source of its home takes another."""
    org, token = _owner(control_plane_url, mint_test_token, ch_client, worker_source_org, "push")
    _assign_notes(control_plane_url, mint_test_token, ch_client, org, WORKER, OTHER, **PUSH)
    poll = {"org": org, "readers": ["push"], "profile_digests": [PUSH_PROFILE_DIGEST]}
    for named in ({"namespace": OTHER, "name": "notes"}, {"namespace": HOME, "name": "absent"}):
        answer = _post(control_plane_url, token, "knowledge.source.worker.claim", poll | named)
        assert answer.status_code == 200, answer.text[:300]
        assert answer.json()["status"] == "none", answer.text[:300]
    named = {"namespace": HOME, "name": "notes"}
    answer = _post(control_plane_url, token, "knowledge.source.worker.claim", poll | named)
    assert answer.status_code == 200, answer.text[:300]
    turn = answer.json()
    assert turn["status"] == "claimed", answer.text[:300]
    assert (turn["source"]["namespace"], turn["source"]["name"]) == (HOME, "notes")
    assert "push_contract" in turn["server_features"]


def test_an_owner_webhook_that_takes_no_erasure_notice_is_refused(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a push assignment naming a webhook id the namespace does not hold is
    stored, or when its refusal does not name the field."""
    org, _ = _owner(control_plane_url, mint_test_token, ch_client, worker_source_org, "push")
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    body = {
        "org": org,
        "namespace": HOME,
        "name": "notes",
        "worker_subject": WORKER,
        "ref": "notes-1",
        "generation": 2,
        "owner_webhook": "wh-0000",
        **PUSH,
    }
    refused = _post(control_plane_url, host, "knowledge.source.worker_assign", body)
    detail = refused.json()["detail"]
    assert (refused.status_code, detail["code"], detail["reason"]) == (
        422,
        "VALIDATION_FAILED",
        "owner_webhook_unknown",
    ), refused.text[:300]
    assert detail["field"] == "owner_webhook"
