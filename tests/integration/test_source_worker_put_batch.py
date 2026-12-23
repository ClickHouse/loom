"""knowledge.source.worker.put_batch against a running server: a batch of a turn's
documents is stored as each put would store it, a batch sent again with its idempotency
key answers what the first answered and writes nothing, and a caller who is not the
source's worker subject is answered as for a source that does not exist
(docs/architecture/document-sources.md#a-worker-subjects-turn)."""

from __future__ import annotations

import uuid
from typing import Any

import httpx

from tests.integration._resources import unique_org
from tests.integration.test_source_worker_turn_ch import (
    HOME,
    WORKER,
    _assigned,
    _claimed,
    _post,
    _upload,
)

PUT_BATCH = "knowledge.source.worker.put_batch"
STORED = "knowledge.source.worker.stored"


def _batch(base: str, token: str, body: dict[str, Any], key: str) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{PUT_BATCH}",
        json=body,
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": key},
        timeout=60,
    )


def _body(org: str, claim: str, *entries: dict[str, Any]) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": HOME,
        "name": "notes",
        "claim": claim,
        "entries": list(entries),
    }


def test_a_batch_sent_again_with_its_key_answers_the_first_answer(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a batch's entries are not stored as the source's copies, or when the
    same batch sent again with its key answers anything but the first answer or writes a
    second version."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-batch"
    )
    turn = _claimed(control_plane_url, worker, org)
    assert "put_batch" in turn["server_features"]
    body = _body(
        org,
        turn["claim"],
        _upload("page-1", "Tide tables for the north quay."),
        _upload("page-2", "Mooring rules for visiting boats."),
    )
    key = f"batch-{uuid.uuid4()}"
    first = _batch(control_plane_url, worker, body, key)
    assert first.status_code == 200, first.text[:300]
    statuses = [r["status"] for r in first.json()["results"]]
    assert statuses == ["stored", "stored"], first.text[:300]

    again = _batch(control_plane_url, worker, body, key)
    assert again.status_code == 200, again.text[:300]
    assert again.json() == first.json()
    uris = [r["source_uri"] for r in first.json()["results"]]
    versions = ch_client.query(
        "SELECT source_uri, uniqExact(version) FROM loom.documents "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri IN {uris:Array(String)} "
        "GROUP BY source_uri",
        parameters={"org": org, "ns": HOME, "uris": uris},
    ).result_rows
    assert sorted(n for _, n in versions) == [1, 1], versions

    # A new key runs the batch again: each copy is already held, so nothing is written.
    fresh = _batch(control_plane_url, worker, body, f"batch-{uuid.uuid4()}")
    assert [r["status"] for r in fresh.json()["results"]] == ["unchanged", "unchanged"]
    held = _post(
        control_plane_url,
        worker,
        STORED,
        {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]},
    )
    assert held.status_code == 200, held.text[:300]
    assert sorted(i["document_id"] for i in held.json()["items"]) == ["page-1", "page-2"]


def test_knowledge_source_worker_put_batch_out_of_reach_answers_as_missing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a caller outside the namespace is not refused by its role, or when a
    writer of the namespace who is not the source's worker subject is answered otherwise
    than for a source that does not exist, is shown anything of the source, or has its
    entries written."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-batch-reach"
    )
    turn = _claimed(control_plane_url, worker, org)
    mine = _body(org, turn["claim"], _upload("page-1", "Harbour dues for the season."))
    secrets = (turn["claim"], turn["source"]["source_id"], WORKER)
    for token in (
        mint_test_token(org=org, namespaces=["elsewhere"], roles=["writer"], subject="wes"),
        mint_test_token(org=unique_org("other"), namespaces=[HOME], roles=["writer"]),
    ):
        refused = _batch(control_plane_url, token, mine, f"batch-{uuid.uuid4()}")
        assert refused.status_code == 403, refused.text[:300]
        assert not any(s in refused.text for s in secrets), refused.text[:300]

    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    theirs = _batch(control_plane_url, writer, mine, f"batch-{uuid.uuid4()}")
    missing = _batch(control_plane_url, worker, {**mine, "name": "absent"}, f"batch-{uuid.uuid4()}")
    assert theirs.status_code == missing.status_code == 409, (theirs.text, missing.text)
    assert theirs.json()["detail"]["code"] == missing.json()["detail"]["code"] == "CLAIM_LOST"
    assert not any(s in theirs.text for s in secrets), theirs.text[:300]
    written = ch_client.query(
        "SELECT count() FROM loom.documents WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org, "ns": HOME},
    ).result_rows[0][0]
    assert written == 0
    # The worker's own batch is still stored.
    own = _batch(control_plane_url, worker, mine, f"batch-{uuid.uuid4()}")
    assert [r["status"] for r in own.json()["results"]] == ["stored"], own.text[:300]
