"""knowledge.source.worker.put_batch against a running server: a batch of a turn's
documents is stored as each put would store it, in one chunks insert and one documents
insert; a batch sent again with its idempotency key, over HTTP or MCP, answers what the
first answered and writes nothing, and the key with another body is refused; a caller who
is not the source's worker subject is answered as for a source that does not exist, even
with the worker's key; and a body past the request cap is refused before it is read
(docs/architecture/document-sources.md#a-worker-subjects-turn)."""

from __future__ import annotations

import socket
import uuid
from typing import Any

import httpx
import pytest

from server.core import pg
from server.knowledge.api.models_source_worker import BATCH_ENTRIES_MAX
from tests.integration._op_timing import statements_by_call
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
        timeout=180,  # the op's client timeout: a full batch is up to 500 documents
    )


def _body(org: str, claim: str, *entries: dict[str, Any]) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": HOME,
        "name": "notes",
        "claim": claim,
        "entries": list(entries),
    }


def _versions(ch_client: Any, org: str, uris: list[str]) -> list[tuple[str, int]]:
    """Each address's document versions, every row read."""
    rows = ch_client.query(
        "SELECT source_uri, uniqExact(version) FROM loom.documents "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri IN {uris:Array(String)} "
        "GROUP BY source_uri ORDER BY source_uri",
        parameters={"org": org, "ns": HOME, "uris": uris},
    ).result_rows
    return [(str(uri), int(n)) for uri, n in rows]


def _mcp_batch(base: str, token: str, body: dict[str, Any], key: str) -> dict[str, Any]:
    """The result of a put_batch through `loom_op`, keyed by `_idempotency_key`."""
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "loom_op",
            "arguments": {"op": PUT_BATCH, "arguments": {**body, "_idempotency_key": key}},
        },
    }
    answered = httpx.post(
        f"{base}/mcp?toolset=all",
        json=call,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        timeout=60,
    )
    assert answered.status_code == 200 and "error" not in answered.json(), answered.text[:400]
    result = answered.json()["result"]
    assert result["isError"] is False, result
    return dict(result)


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
    # The answer is stored as JSON, which does not keep the order of the first reply's keys.
    assert again.json() == first.json()
    uris = [r["source_uri"] for r in first.json()["results"]]
    versions = _versions(ch_client, org, uris)
    assert [n for _, n in versions] == [1, 1], versions

    # The key names one batch: another body under it is refused, and writes nothing.
    other = {**body, "entries": body["entries"][:1]}
    conflict = _batch(control_plane_url, worker, other, key)
    assert conflict.status_code == 409, conflict.text[:300]
    assert conflict.json()["detail"]["code"] == "IDEMPOTENT_CONFLICT"
    # Another subject's call under the worker's key is its own, not the worker's replay.
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    theirs = _batch(control_plane_url, writer, body, key)
    assert theirs.status_code == 409, theirs.text[:300]
    assert theirs.json()["detail"]["code"] == "CLAIM_LOST"
    assert _versions(ch_client, org, uris) == versions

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


def test_a_batch_sent_again_over_mcp_with_its_key_answers_the_first_answer(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a batch sent through `loom_op` with `_idempotency_key` is not stored, or
    when the same call sent again is not answered from the first answer, marked a replay,
    or writes a second version."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-batch-mcp"
    )
    turn = _claimed(control_plane_url, worker, org)
    body = _body(
        org,
        turn["claim"],
        _upload("page-1", "Tide tables for the south quay."),
        _upload("page-2", "Harbour dues for visiting boats."),
    )
    key = f"batch-{uuid.uuid4()}"
    first = _mcp_batch(control_plane_url, worker, body, key)
    results = first["structuredContent"]["results"]
    assert [r["status"] for r in results] == ["stored", "stored"], first
    again = _mcp_batch(control_plane_url, worker, body, key)
    assert again.get("_meta", {}).get("idempotentReplay") is True, again
    assert again["structuredContent"] == first["structuredContent"]
    versions = _versions(ch_client, org, [r["source_uri"] for r in results])
    assert [n for _, n in versions] == [1, 1], versions


def test_a_batch_past_the_request_cap_is_refused_before_it_is_read(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a put_batch that declares a body past the server's request cap (32 MiB
    by default) is read rather than refused 413 PAYLOAD_TOO_LARGE, or writes anything. The
    cap answers on the declared length alone, so the call sends no body: a body the
    server never reads could fail the send before the answer is read."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-batch-cap"
    )
    url = httpx.URL(control_plane_url)
    head = (
        f"POST /v1/{PUT_BATCH} HTTP/1.1\r\nHost: {url.host}\r\n"
        f"Authorization: Bearer {worker}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {33 * 1024 * 1024}\r\nConnection: close\r\n\r\n"
    )
    answer = b""
    with socket.create_connection((url.host, url.port or 80), timeout=30) as sock:
        sock.sendall(head.encode())
        while chunk := sock.recv(65536):
            answer += chunk
    assert answer.split(b" ", 2)[1] == b"413", answer[:300]
    assert b"PAYLOAD_TOO_LARGE" in answer, answer[:300]
    written = ch_client.query(
        "SELECT count() FROM loom.documents WHERE org = {org:String}", parameters={"org": org}
    ).result_rows[0][0]
    assert written == 0


def test_a_batch_is_one_chunks_insert_and_one_documents_insert(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a full batch of new documents writes its chunks or its document rows in
    more than one insert each, or when a copy does not read back with its fields. The
    document rows are inserted into ClickHouse under its authority alone."""
    if pg.enabled():
        pytest.skip("the document rows are committed to Postgres under its authority")
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "worker-batch-inserts"
    )
    turn = _claimed(control_plane_url, worker, org)
    n = BATCH_ENTRIES_MAX
    entries = [
        _upload(f"page-{i}", f"# Berth {i}\n\nBoats at berth {i} leave before low water.")
        for i in range(n)
    ]
    answer = _batch(
        control_plane_url, worker, _body(org, turn["claim"], *entries), f"batch-{uuid.uuid4()}"
    )
    assert answer.status_code == 200, answer.text[:300]
    results = answer.json()["results"]
    assert [r["status"] for r in results] == ["stored"] * n, answer.text[:300]
    request_id = answer.headers["X-Request-Id"]
    statements = statements_by_call(ch_client, PUT_BATCH, [request_id])[request_id]
    # By the table written: an insert that reads the chunks names them too.
    for table in ("loom.chunks", "loom.documents"):
        into = [
            s for s in statements if s.query.split("(")[0].split()[:3] == ["INSERT", "INTO", table]
        ]
        assert len(into) == 1, (table, statements)
    rows = ch_client.query(
        "SELECT source_uri, title, JSONExtractString(metadata, 'source_document_id') "
        "FROM loom.documents FINAL WHERE org = {org:String} AND namespace = {ns:String} "
        "AND superseded_at IS NULL",
        parameters={"org": org, "ns": HOME},
    ).result_rows
    by_uri = {str(uri): (str(title), str(document_id)) for uri, title, document_id in rows}
    assert {r["source_uri"]: by_uri.get(r["source_uri"]) for r in results} == {
        r["source_uri"]: (f"Page page-{i}", f"page-{i}") for i, r in enumerate(results)
    }
