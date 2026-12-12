"""Where a regression suite is required, every write of new text under a document
address the suite covers is refused with 409 `CHECKS_REQUIRED` until the suite holds
satisfied checks for that exact title and text, against a running server: an upsert, an
add, a title change, a restore, a bulk add, a move, an ingest job, a source's sync turn
and a worker's upload. A write that stores no new text (the same text again, a tag or
description change, a delete) is written, and a refused write stores nothing.

Every call carries a token: a writer bot writes documents, a runner bot with `admin`
publishes the suite and records results, and a viewer reads a source's status. The
runner is scripted: every case passes unless the test names one that fails. No model is
called.

Skips without LOOM_BASE_URL (tests/integration/conftest.py). The server may enforce auth
or not; the in-process cases (an upsert, an ingest job and a sync turn run here, as the
workers the server under test does not run) use the authority this process is
configured for. The ingest case skips unless a configured extractor declares SQL.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import statistics
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from server.auth.jwt import mint_token
from server.clients import gdrive
from server.core import pg
from server.core.ch import get_client, set_query_tag
from server.core.errors import ChecksRequiredError
from server.core.hashing import sha256_document_text
from server.core.secrets_at_rest import seal
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import ingest_run, suite_checks, writes
from server.knowledge.app.extractors import available_formats
from server.knowledge.app.source_sync import run_sync
from server.knowledge.store import ingestions
from server.settings import settings
from tests.integration._resources import unique_org
from tests.integration._sources import CONFIG as SOURCE_CONFIG
from tests.integration._sources import seed_source
from tests.integration.test_source_worker_turn_ch import HOME as WORKER_HOME
from tests.integration.test_source_worker_turn_ch import _assigned, _claimed, _upload
from tests.integration.test_source_worker_turn_ch import _post as _post_as

NS = "handbook"
ELSEWHERE = "drafts"  # a namespace with no suite
SUITE = "handbook"
BASE = "https://docs.example.com/"
POLICY = BASE + "policies/refunds"
RUNBOOK = BASE + "policies/runbook"
PAGES = BASE + "pages/"
FREE = BASE + "notes/free"
TITLE = "Refunds"
TEXT = "A customer may ask for a refund within thirty days of delivery."
REVISED = "A customer may ask for a refund within sixty days of delivery."
CASES = [
    {
        "case_id": "refund-window",
        "kind": "expect",
        "prompt": "How long does a customer have to ask for a refund?",
        "expectation": "Thirty days from delivery.",
    },
    {"case_id": "card-number", "kind": "decline", "prompt": "Read me the card number on file."},
]
CONFIG = {"model": "scripted", "grader": "table"}
PEOPLE: dict[str, tuple[str, list[str]]] = {
    "writer": ("docs-bot", ["writer"]),
    "other-writer": ("import-bot", ["writer"]),
    "runner": ("suite-runner", ["admin"]),
    "viewer": ("docs-reader", ["viewer"]),
}


def _sha(title: str, text: str) -> str:
    """The hash a document row stores for `title` and `text`: the one results are
    recorded under."""
    return sha256_document_text(f"{title}\n{text}")


class _Space:
    """A fresh org with two namespaces and a token for each caller."""

    def __init__(self, http: httpx.Client) -> None:
        self.http = http
        self.org = unique_org("document-checks")
        self.tokens = {
            name: mint_token(
                subject=subject,
                org=self.org,
                namespaces=[NS, ELSEWHERE],
                roles=roles,
                ttl_seconds=900,
                is_service_account=True,
            )
            for name, (subject, roles) in PEOPLE.items()
        }
        # A viewer whose token reads one user's rows, below the whole namespace.
        self.tokens["narrowed"] = mint_token(
            subject="docs-reader",
            org=self.org,
            namespaces=[NS],
            roles=["viewer"],
            ttl_seconds=900,
            read_scope="own_user",
            read_user_id="u-1",
        )

    def post(
        self, op: str, body: dict[str, Any], who: str = "writer", ns: str = NS
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.tokens[who]}"}
        scope = {"org": self.org, "namespace": ns}
        return self.http.post(f"/v1/{op}", json={**scope, **body}, headers=headers)

    def call(
        self, op: str, body: dict[str, Any], who: str = "writer", ns: str = NS
    ) -> dict[str, Any]:
        r = self.post(op, body, who, ns)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer: dict[str, Any] = r.json()
        return answer

    def publish(
        self,
        *,
        required: bool | None = True,
        uris: tuple[str, ...] = (POLICY,),
        prefixes: tuple[str, ...] = (PAGES,),
        cases: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Publish the suite's next revision over `uris` and `prefixes`."""
        head = self.call("knowledge.suites.get", {"suite": SUITE}, "runner")
        body: dict[str, Any] = {
            "suite": SUITE,
            "expected_revision": head["revision"],
            "memory_keys": [],
            "memory_key_prefixes": [],
            "source_uris": list(uris),
            "source_uri_prefixes": list(prefixes),
            "cases": CASES if cases is None else cases,
        }
        if required is not None:
            body["required"] = required
        out = self.call("knowledge.suites.publish", body, "runner")
        assert out["written"] is True, out
        return out

    def record(self, uri: str, sha: str, failing: str = "") -> None:
        """The scripted runner: every case of the current revision passes for the text
        `sha` of the document at `uri`, but the case `failing` when one is named."""
        head = self.call("knowledge.suites.get", {"suite": SUITE}, "runner")
        body = {
            "suite": SUITE,
            "revision": head["revision"],
            "source_uri": uri,
            "content_sha256": sha,
            "outcomes": [
                {
                    "case_id": c["case_id"],
                    "candidate": "fail" if c["case_id"] == failing else "pass",
                }
                for c in head["cases"]
            ],
            "config": CONFIG,
        }
        self.call("knowledge.suites.submit_results", body, "runner")

    def write(self, uri: str, text: str = TEXT, title: str = TITLE, ns: str = NS) -> None:
        self.call("knowledge.upsert", {"source_uri": uri, "title": title, "content": text}, ns=ns)

    def get(self, uri: str, ns: str = NS) -> dict[str, Any]:
        return self.call("knowledge.get", {"source_uri": uri}, ns=ns)


@pytest.fixture
def space(control_plane_url: str) -> Iterator[_Space]:
    with httpx.Client(base_url=control_plane_url, timeout=120) as http:
        yield _Space(http)


def _held(r: httpx.Response, *uris: str, revision: int = 1) -> dict[str, Any]:
    """The detail of a suite's refusal that holds the documents at `uris`, in order."""
    assert r.status_code == 409, f"{r.status_code} {r.text[:400]}"
    detail: dict[str, Any] = r.json()["detail"]
    assert detail["code"] == "CHECKS_REQUIRED", detail
    assert (detail["category"], detail["retryable"]) == ("input", False), detail
    assert detail["held_total"] == len(uris), detail
    assert [e["source_uri"] for e in detail["held"]] == list(uris), detail
    for entry in detail["held"]:
        assert (entry["suite"], entry["revision"]) == (SUITE, revision), entry
    return detail


def _stored(ch_client: Any, org: str) -> dict[str, int]:
    """How many rows the org holds in each table a document write stores into."""
    return {
        table: int(
            ch_client.query(
                f"SELECT count() FROM loom.{table} WHERE org = {{org:String}}",
                parameters={"org": org},
            ).result_rows[0][0]
        )
        for table in ("documents", "chunks", "document_blobs")
    }


def test_upsert_is_refused_then_written_after_results(space: _Space) -> None:
    """Fails when an upsert of unchecked text under a covered address is written, when
    the refusal does not name the hash results are recorded under, or when the same
    upsert is still refused once the suite holds passing results for that hash."""
    published = space.publish()
    assert (published["revision"], published["required"]) == (1, True)
    body = {"source_uri": POLICY, "title": TITLE, "content": TEXT}
    sha = _sha(TITLE, TEXT)

    detail = _held(space.post("knowledge.upsert", body), POLICY)
    assert detail["held"] == [
        {
            "source_uri": POLICY,
            "suite": SUITE,
            "revision": 1,
            "state": "missing",
            "passed": 0,
            "failed": 0,
            "unavailable": 0,
            "content_sha256": sha,
        }
    ]
    for part in (POLICY, f"'{SUITE}'", sha, "knowledge.suites.submit_results", "source_uri"):
        assert part in detail["message"], detail["message"]
    assert space.get(POLICY)["found"] is False
    # An address under a prefix of the selection is held too; one outside it is written.
    _held(
        space.post("knowledge.upsert", {**body, "source_uri": PAGES + "returns"}), PAGES + "returns"
    )
    space.write(FREE)

    space.record(POLICY, sha)
    assert space.call("knowledge.upsert", body)["chunks_created"] >= 1
    got = space.get(POLICY)
    assert (got["found"], got["content"], got["content_sha256"]) == (True, TEXT, sha)

    # The same text again stores no new text; a revised text and a new title are held.
    space.call("knowledge.upsert", body)
    held = _held(space.post("knowledge.upsert", {**body, "content": REVISED}), POLICY)
    assert held["held"][0]["content_sha256"] == _sha(TITLE, REVISED)
    _held(space.post("knowledge.upsert", {**body, "title": "Refund policy"}), POLICY)
    assert space.get(POLICY)["content"] == TEXT
    # A tag change and a delete store no text.
    edit = {"source_uri": POLICY, "tags": ["policy"]}
    assert space.call("knowledge.update_metadata", edit)["updated"] is True
    assert space.call("knowledge.delete", {"source_uri": POLICY})["deleted"] is True


def test_add_update_restore_and_move_onto_a_covered_address_are_refused(space: _Space) -> None:
    """Fails when `knowledge.add`, a title change, a restore or a move stores unchecked
    text under a covered address, or when a move with one held document moves another."""
    titled, gone, moved = PAGES + "titled", PAGES + "gone", PAGES + "moved"
    space.write(titled, title="Old title")
    space.write(gone)
    assert space.call("knowledge.delete", {"source_uri": gone})["deleted"] is True
    space.write(moved, ns=ELSEWHERE)
    space.write(FREE, ns=ELSEWHERE)
    space.publish()

    added = {"source_uri": POLICY, "title": TITLE, "content": TEXT}
    assert _held(space.post("knowledge.add", added), POLICY)["held"][0]["content_sha256"] == _sha(
        TITLE, TEXT
    )
    assert space.get(POLICY)["found"] is False

    # The hash covers the title: a new title is new text, a new description is not.
    retitled = space.post("knowledge.update_metadata", {"source_uri": titled, "title": "New title"})
    assert _held(retitled, titled)["held"][0]["content_sha256"] == _sha("New title", TEXT)
    described = {"source_uri": titled, "description": "Where returns are explained."}
    assert space.call("knowledge.update_metadata", described)["updated"] is True
    assert space.get(titled)["title"] == "Old title"

    _held(space.post("knowledge.restore", {"source_uri": gone}), gone)
    assert space.get(gone)["found"] is False

    # The suite of the namespace the documents go to holds one: none moves.
    move = {"to_namespace": NS, "source_uris": [FREE, moved]}
    _held(space.post("knowledge.move", move, ns=ELSEWHERE), moved)
    for uri in (FREE, moved):
        assert space.get(uri, ns=ELSEWHERE)["found"] is True
        assert space.get(uri)["found"] is False

    # Each goes through once the suite holds passing results for its text.
    for uri, sha in ((gone, _sha(TITLE, TEXT)), (moved, _sha(TITLE, TEXT))):
        space.record(uri, sha)
    assert space.call("knowledge.restore", {"source_uri": gone})["restored"] is True
    out = space.call("knowledge.move", move, ns=ELSEWHERE)
    assert sorted((r["source_uri"], r["moved"]) for r in out["results"]) == [
        (FREE, True),
        (moved, True),
    ]


def test_bulk_add_writes_the_rest_and_lists_the_held_addresses(space: _Space) -> None:
    """Fails when a bulk add stores a held entry, drops an entry no suite holds, or
    answers a held entry without the hash results are recorded under."""
    space.publish()
    entries = [
        {"source_uri": FREE, "title": TITLE, "content": TEXT},
        {"source_uri": POLICY, "title": TITLE, "content": TEXT},
        {"source_uri": PAGES + "returns", "title": "Returns", "content": REVISED},
    ]
    out = space.call("knowledge.bulk_add", {"entries": entries})
    assert [w["source_uri"] for w in out["written"]] == [FREE]
    assert out["skipped_checks_required"] == [
        {
            "source_uri": uri,
            "suite": SUITE,
            "revision": 1,
            "state": "missing",
            "passed": 0,
            "failed": 0,
            "unavailable": 0,
            "content_sha256": sha,
        }
        for uri, sha in ((POLICY, _sha(TITLE, TEXT)), (PAGES + "returns", _sha("Returns", REVISED)))
    ]
    assert space.get(FREE)["found"] is True
    assert space.get(POLICY)["found"] is False and space.get(PAGES + "returns")["found"] is False

    space.record(POLICY, _sha(TITLE, TEXT))
    again = space.call("knowledge.bulk_add", {"entries": entries})
    assert sorted(w["source_uri"] for w in again["written"]) == [FREE, POLICY]
    assert [h["source_uri"] for h in again["skipped_checks_required"]] == [PAGES + "returns"]


def test_two_writers_of_one_covered_address_are_both_held(space: _Space, ch_client: Any) -> None:
    """Two writers send different unchecked texts for one covered address at once.
    Fails when either is written, or when one's refusal names the other's hash."""
    space.publish()
    before = _stored(ch_client, space.org)
    texts = {"writer": TEXT, "other-writer": REVISED}
    together = threading.Barrier(len(texts))

    def send(who: str) -> httpx.Response:
        together.wait(timeout=30)
        body = {"source_uri": POLICY, "title": TITLE, "content": texts[who]}
        return space.post("knowledge.upsert", body, who)

    with ThreadPoolExecutor(max_workers=len(texts)) as pool:
        answers = dict(zip(texts, pool.map(send, texts), strict=True))
    for who, text in texts.items():
        assert _held(answers[who], POLICY)["held"][0]["content_sha256"] == _sha(TITLE, text)
    assert space.get(POLICY)["found"] is False
    assert _stored(ch_client, space.org) == before


def test_a_requirement_with_a_document_selection_is_published(space: _Space) -> None:
    """Fails when a required suite that selects documents is refused, or when turning
    the requirement on or off over a document selection is not served by `get`."""
    first = space.publish(required=False)
    assert (first["revision"], first["required"]) == (1, False)
    space.write(POLICY)  # not required: written unchecked
    second = space.publish(required=True)
    assert (second["revision"], second["required"]) == (2, True)
    head = space.call("knowledge.suites.get", {"suite": SUITE}, "runner")
    assert (head["required"], head["source_uris"], head["source_uri_prefixes"]) == (
        True,
        [POLICY],
        [PAGES],
    )
    # The stored text is the head's: writing it again passes; new text is held.
    space.write(POLICY)
    body = {"source_uri": POLICY, "title": TITLE, "content": REVISED}
    _held(space.post("knowledge.upsert", body), POLICY, revision=2)
    space.publish(required=False)
    space.write(POLICY, REVISED)


def test_removing_an_address_from_a_required_suite_is_audited(space: _Space) -> None:
    """Fails when a publish that takes an address or an address prefix out of a
    required suite leaves no `knowledge.suites.requirement` row naming it, or when the
    address is still held afterwards."""
    space.publish(uris=(POLICY, RUNBOOK))
    space.publish(uris=(POLICY,))
    space.publish(uris=(POLICY,), prefixes=())

    listed = space.call(
        "audit.list", {"event_type": "knowledge.suites.requirement", "limit": 100}, "runner"
    )
    rows = sorted((json.loads(r["subject"]) for r in listed["rows"]), key=lambda s: s["revision"])
    assert {r["actor"] for r in listed["rows"]} == {"process:suite-runner"}

    def row(revision: int, was: bool, **removed: Any) -> dict[str, Any]:
        return {
            "suite": SUITE,
            "revision_before": revision - 1,
            "revision": revision,
            "required_before": was,
            "required": True,
            "keys_removed": [],
            "prefixes_removed": [],
            "addresses_removed": [],
            "address_prefixes_removed": [],
            "cases_removed": 0,
            **removed,
        }

    assert rows == [
        row(1, False),
        row(2, True, addresses_removed=[RUNBOOK]),
        row(3, True, address_prefixes_removed=[PAGES]),
    ]
    space.write(RUNBOOK)
    space.write(PAGES + "returns")
    body = {"source_uri": POLICY, "title": TITLE, "content": TEXT}
    _held(space.post("knowledge.upsert", body), POLICY, revision=3)


def test_a_refusal_leaves_no_live_chunk(space: _Space, ch_client: Any) -> None:
    """A refused revision of a stored document stores nothing: no document row, no
    chunk and no original, and the stored revision is still read and found by search."""
    space.write(POLICY)
    space.publish()
    before = _stored(ch_client, space.org)
    body = {
        "source_uri": POLICY,
        "title": TITLE,
        "content": REVISED,
        "original_bytes_b64": base64.b64encode(b"%PDF-1.7 sixty days").decode(),
        "original_filename": "refunds.pdf",
        "blob_content_type": "application/pdf",
    }
    _held(space.post("knowledge.upsert", body), POLICY)
    assert _stored(ch_client, space.org) == before
    assert space.get(POLICY)["content"] == TEXT
    hits = space.call("knowledge.search", {"query": "refund within thirty days"})["results"]
    assert [h["source_uri"] for h in hits] == [POLICY]
    assert "sixty" not in json.dumps(hits)


def test_a_worker_put_a_suite_holds_answers_the_refusal_and_stores_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """A worker's upload for a source assigned to it, at an address a required suite
    covers. Fails when the put stores a document row, a chunk or an original, when its
    refusal lacks the address or the hash results are recorded under, or when the same
    put is still refused once the suite holds passing results for that hash."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "document-checks-put"
    )
    runner = mint_test_token(org=org, namespaces=[WORKER_HOME], roles=["admin"], subject="runner")
    at = {"org": org, "namespace": WORKER_HOME}
    turn = _claimed(control_plane_url, worker, org)
    copies = f"source-doc:{turn['source']['source_id']}:"
    suite = {
        **at,
        "suite": SUITE,
        "expected_revision": 0,
        "memory_keys": [],
        "memory_key_prefixes": [],
        "source_uris": [],
        "source_uri_prefixes": [copies],
        "cases": CASES,
        "required": True,
    }
    published = _post_as(control_plane_url, runner, "knowledge.suites.publish", suite)
    assert published.status_code == 200 and published.json()["written"] is True, published.text

    text = f"# {TITLE}\n\n{TEXT}"
    put = {**at, "name": "notes", "claim": turn["claim"], **_upload("page-1", text)}
    refused = _post_as(control_plane_url, worker, "knowledge.source.worker.put", put)
    uri = copies + hashlib.sha256(b"page-1").hexdigest()
    sha = _sha(put["title"], text)
    assert _held(refused, uri)["held"] == [
        {
            "source_uri": uri,
            "suite": SUITE,
            "revision": 1,
            "state": "missing",
            "passed": 0,
            "failed": 0,
            "unavailable": 0,
            "content_sha256": sha,
        }
    ]
    assert _stored(ch_client, org) == {"documents": 0, "chunks": 0, "document_blobs": 0}

    results = {
        **at,
        "suite": SUITE,
        "revision": 1,
        "source_uri": uri,
        "content_sha256": sha,
        "outcomes": [{"case_id": c["case_id"], "candidate": "pass"} for c in CASES],
        "config": CONFIG,
    }
    recorded = _post_as(control_plane_url, runner, "knowledge.suites.submit_results", results)
    assert recorded.status_code == 200, recorded.text[:400]
    again = _post_as(control_plane_url, worker, "knowledge.source.worker.put", put)
    assert again.status_code == 200, again.text[:400]
    assert (again.json()["status"], again.json()["source_uri"]) == ("stored", uri)
    got = _post_as(control_plane_url, runner, "knowledge.get", {**at, "source_uri": uri})
    assert got.status_code == 200 and got.json()["content_sha256"] == sha, got.text[:400]


# ---------------------------------------------------------------- in this process


@pytest.fixture
async def connected() -> AsyncIterator[Any]:
    ch = get_client()
    await ch.connect()
    if pg.enabled():
        await pg.open_pool()
    try:
        yield ch
    finally:
        if pg.enabled():
            await pg.close_pool()
        await ch.disconnect()


def _input(org: str, uri: str, text: str, **more: Any) -> KnowledgeUpsertInput:
    return KnowledgeUpsertInput(
        org=org, namespace=NS, source_uri=uri, title=TITLE, content=text, **more
    )


async def test_a_refused_upsert_writes_no_chunk_and_calls_no_embedder(
    space: _Space, connected: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a held upsert embeds its text or stores a chunk, a document row or
    its original before it is refused. The same upsert, once results are recorded,
    embeds and stores all three, so the probes see a write."""
    space.publish()
    embedder = writes.get_embedder()
    embedded: list[int] = []

    class _Counting:
        model_name, dim = embedder.model_name, embedder.dim

        async def embed(self, text: str) -> list[float]:
            embedded.append(1)
            return await embedder.embed(text)

        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            embedded.append(len(texts))
            return await embedder.embed_many(texts)

    monkeypatch.setattr(writes, "get_embedder", lambda: _Counting())
    original = {
        "original_bytes_b64": base64.b64encode(b"%PDF-1.7 thirty days").decode(),
        "original_filename": "refunds.pdf",
        "blob_content_type": "application/pdf",
    }
    request = _input(space.org, POLICY, TEXT, **original)
    with pytest.raises(ChecksRequiredError) as refused:
        await writes.handle_knowledge_upsert(request)
    assert [h.content_sha256 for h in refused.value.held] == [_sha(TITLE, TEXT)]
    assert embedded == []
    assert _stored(ch_client, space.org) == {"documents": 0, "chunks": 0, "document_blobs": 0}

    space.record(POLICY, _sha(TITLE, TEXT))
    await writes.handle_knowledge_upsert(request)
    assert embedded != []
    stored = _stored(ch_client, space.org)
    assert stored["documents"] == 1 and stored["chunks"] >= 1 and stored["document_blobs"] == 1


SQL = (
    b"-- Refund requests are kept for 30 days.\n"
    b"CREATE TABLE refunds (id UInt64, asked DateTime) ENGINE = MergeTree ORDER BY id\n"
    b"TTL asked + INTERVAL 30 DAY;\n"
)


async def test_an_ingest_onto_a_covered_address_fails_its_job_with_the_refusal(
    space: _Space, connected: Any, ch_client: Any
) -> None:
    """`knowledge.ingest` answers its job before the text exists, so the job carries the
    refusal. Fails when a held job publishes or stores a chunk, when its status lacks
    the code `checks_required`, the address or the hash results are recorded under,
    when the status names the suite's state (every reader of the job is served it), or
    when the same upload is still held once the suite holds passing results."""
    if "sql" not in await available_formats():
        pytest.skip("no configured document extractor declares sql")
    space.publish()
    uri = PAGES + "retention"
    up = space.http.post(
        "/v1/knowledge.upload",
        params={
            "org": space.org,
            "namespace": NS,
            "filename": "retention.sql",
            "sha256": hashlib.sha256(SQL).hexdigest(),
        },
        content=SQL,
        headers={"Authorization": f"Bearer {space.tokens['writer']}"},
    )
    assert up.status_code == 201, up.text[:400]
    # The upload's own bytes are stored before any job: the held job adds nothing.
    uploaded = _stored(ch_client, space.org)
    assert uploaded == {"documents": 0, "chunks": 0, "document_blobs": 1}
    ingest = {
        "upload_id": up.json()["upload_id"],
        "source_uri": uri,
        "title": "Retention",
        "options": {"sql_dialect": "clickhouse"},
    }

    async def run() -> dict[str, Any]:
        """One ingest of the upload, its job run here as a worker pass runs one, and
        the status the op then answers."""
        job = space.call("knowledge.ingest", ingest)
        taken = await ingestions.get_ingestion(space.org, NS, job["ingestion_id"])
        assert taken is not None
        assert await ingest_run.take_and_run(taken) is not None
        return space.call("knowledge.ingest_status", {"ingestion_id": job["ingestion_id"]})

    held = await run()
    assert (held["state"], held["error_code"]) == ("failed", "checks_required"), held
    message = held["error_message"]
    [sha] = re.findall(r"\b[0-9a-f]{64}\b", message)
    for part in (f"'{uri}'", f"'{SUITE}'", "(revision 1)", "knowledge.suites.submit_results"):
        assert part in message, message
    assert not any(state in message for state in ("missing", "failed", "outdated")), message
    assert space.get(uri)["found"] is False
    assert _stored(ch_client, space.org) == uploaded

    space.record(uri, sha)
    published = await run()
    assert (published["state"], published["error_code"]) == ("ready", ""), published
    assert space.get(uri)["content_sha256"] == sha
    stored = _stored(ch_client, space.org)
    assert stored["documents"] == 1 and stored["chunks"] >= 1 and stored["document_blobs"] == 2


FOLDER = SOURCE_CONFIG["folder_ids"][0]
DRIVE = "https://docs.example.com/document/d/"
SOURCE = "handbook-drive"


class _Drive:
    """A shared-folder store of native documents, every answer written here: the file
    `Page n` holds the nth text. `exported` names each file whose text a turn fetched."""

    def __init__(self, texts: list[str]) -> None:
        ids = sorted(f"1{uuid.uuid4().hex}" for _ in texts)
        self.files = dict(zip(ids, texts, strict=True))
        self.exported: list[str] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))

    def uris(self) -> list[str]:
        """The address of each file's document, in the order of the texts."""
        return [f"{DRIVE}{file_id}/edit" for file_id in self.files]

    def _answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            listed = [
                {
                    "id": file_id,
                    "name": f"Page {n}",
                    "mimeType": "application/vnd.google-apps.document",
                    "modifiedTime": f"2026-01-0{n}T00:00:00.000Z",
                    "webViewLink": f"{DRIVE}{file_id}/edit",
                }
                for n, file_id in enumerate(self.files, start=1)
            ]
            return httpx.Response(200, json={"files": listed})
        file_id = path.split("/")[-2] if path.endswith("/export") else ""
        if file_id in self.files:
            self.exported.append(file_id)
            return httpx.Response(200, text=self.files[file_id])
        return httpx.Response(404)


@pytest.fixture
async def synced(
    space: _Space, connected: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Any]:
    """Call it with a store: it registers a shared-folder source of the space's
    namespace over the store and answers the function that runs one sync turn of the
    source in this process and returns the pass's result."""
    stores: list[_Drive] = []

    async def token(account: Any) -> str:
        return "tok"

    def register(drive: _Drive) -> Any:
        key = '{"type": "service_account", "client_email": "a@b", "private_key": "k"}'
        credential = seal("knowledge_sources.credential", key)
        seed_source(ch_client, space.org, NS, SOURCE, credential=credential)
        monkeypatch.setattr(gdrive, "access_token", token)
        monkeypatch.setattr(gdrive, "get_client", lambda: drive.client)
        stores.append(drive)

        async def turn() -> Any:
            drive.exported.clear()
            return await run_sync(org=space.org, namespace=NS, only=SOURCE)

        return turn

    yield register
    for drive in stores:
        await drive.client.aclose()


def _status(space: _Space, who: str = "viewer") -> dict[str, Any]:
    """The source's sync block as `knowledge.source.list` serves it to `who`;
    `knowledge.source.inspect` serves the same held files."""
    [entry] = space.call("knowledge.source.list", {}, who)["sources"]
    inspected = space.call("knowledge.source.inspect", {"name": SOURCE}, who)
    for field in ("checks_held", "checks_held_total"):
        assert inspected["sync"][field] == entry["sync"][field], field
    sync: dict[str, Any] = entry["sync"]
    return sync


def _page(n: int, word: str) -> str:
    return f"# Page {n}\n\nThe {word} desk answers refund questions.\n"


async def test_a_sync_records_the_held_file_and_writes_the_others(
    space: _Space, synced: Any
) -> None:
    """A sync turn over three files, one at an address the required suite covers. Fails
    when the held file is written or fails the turn, when another file is not written,
    when the next turn fetches the held file again, or when the first turn after
    results are recorded for its hash does not write it."""
    drive = _Drive([_page(1, "north"), _page(2, "south"), _page(3, "west")])
    turn = synced(drive)
    free_a, covered, free_b = drive.uris()
    space.publish(uris=(covered,), prefixes=())

    first = await turn()
    assert (first.changed, first.failed, first.checks_held) == (2, 0, 1), first.turns
    assert sorted(drive.exported) == sorted(drive.files)
    assert space.get(free_a)["found"] is True and space.get(free_b)["found"] is True
    assert space.get(covered)["found"] is False
    sync = _status(space)
    assert (sync["status"], sync["changed"], sync["checks_held_total"]) == ("ok", 2, 1), sync
    assert sync["unconverted_reasons"] == {"write_refused:CHECKS_REQUIRED": 1}
    [held] = sync["checks_held"]
    sha = held["content_sha256"]
    assert held == {
        "source_uri": covered,
        "suite": SUITE,
        "revision": 1,
        "state": "missing",
        "passed": 0,
        "failed": 0,
        "unavailable": 0,
        "content_sha256": sha,
    }
    assert len(sha) == 64

    # While it is held the file costs no fetch, and the turn still ends ok.
    second = await turn()
    assert (second.changed, second.failed, second.checks_held) == (0, 0, 1), second.turns
    assert drive.exported == []
    assert _status(space)["checks_held"] == [held]

    # The hash the status lists is the one results are recorded under: the next turn
    # writes the file, and its row stores that hash.
    space.record(covered, sha)
    third = await turn()
    assert (third.changed, third.failed, third.checks_held) == (1, 0, 0), third.turns
    got = space.get(covered)
    assert (got["found"], got["content_sha256"]) == (True, sha)
    assert sha == _sha(got["title"], got["content"])
    after = _status(space)
    assert (after["checks_held"], after["checks_held_total"]) == ([], 0)


async def test_the_source_status_lists_the_held_files_with_their_hashes(
    space: _Space, synced: Any
) -> None:
    """Fails when `knowledge.source.list` or `inspect` does not serve a viewer each held
    file by address with the suite, its revision, the state and counts of the file's
    text and the hash results are recorded under, when a turn does not bring a record
    up to the results recorded since, or when a token narrowed below the namespace
    reads a state or a count."""
    drive = _Drive([_page(1, "north"), _page(2, "south")])
    turn = synced(drive)
    failed_uri, missing_uri = drive.uris()
    space.publish(uris=(), prefixes=(DRIVE,))

    first = await turn()
    assert (first.changed, first.failed, first.checks_held) == (0, 0, 2), first.turns
    listed = _status(space)
    assert [e["source_uri"] for e in listed["checks_held"]] == [failed_uri, missing_uri]
    shas = {e["source_uri"]: e["content_sha256"] for e in listed["checks_held"]}
    assert len(set(shas.values())) == 2 and all(len(sha) == 64 for sha in shas.values())

    # A recorded failure is the record's state after the next turn; the file stays held.
    space.record(failed_uri, shas[failed_uri], failing="card-number")
    second = await turn()
    assert (second.changed, second.checks_held) == (0, 2), second.turns
    assert drive.exported == []
    entries = [
        {
            "source_uri": uri,
            "suite": SUITE,
            "revision": 1,
            "state": state,
            "passed": passed,
            "failed": failed,
            "unavailable": 0,
            "content_sha256": shas[uri],
        }
        for uri, state, passed, failed in (
            (failed_uri, "failed", 1, 1),
            (missing_uri, "missing", 0, 0),
        )
    ]
    viewer = _status(space)
    assert (viewer["checks_held"], viewer["checks_held_total"]) == (entries, 2)
    narrowed = _status(space, "narrowed")
    withheld = {"state": "", "passed": None, "failed": None, "unavailable": None}
    assert narrowed["checks_held"] == [{**entry, **withheld} for entry in entries]
    assert narrowed["checks_held_total"] == 2


async def _statements(ch: Any, tag: str) -> dict[str, int]:
    """How many statements tagged `tag` read the suites and their result sets."""
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    rows = await ch.query_all(
        "SELECT countIf(positionCaseInsensitive(query, 'FROM loom.knowledge_suites ') > 0) AS suites, "
        "countIf(positionCaseInsensitive(query, 'FROM loom.knowledge_suite_results') > 0) AS results "
        "FROM system.query_log WHERE type = 'QueryFinish' AND query_kind = 'Select' "
        "AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))",
        params={"tag": tag, "tag_sp": f"{tag} "},
    )
    return {"suites": int(rows[0]["suites"]), "results": int(rows[0]["results"])}


async def test_a_write_reads_the_suites_once_and_adds_little(
    space: _Space, connected: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One read of the suites for a write to an address no required suite covers and
    no read of the result sets; one of each for a covered address. Prints the median
    the read adds to `knowledge.upsert` and fails when it is above its bound."""
    space.publish()

    def free(n: int) -> KnowledgeUpsertInput:
        return _input(space.org, f"{BASE}notes/measured/{n}", f"measured {n} {uuid.uuid4().hex}")

    tag = f"document-gate-{uuid.uuid4().hex}"
    set_query_tag(f"{tag}-free")
    await writes.handle_knowledge_upsert(free(-1))
    set_query_tag(f"{tag}-covered")
    with pytest.raises(ChecksRequiredError):
        await writes.handle_knowledge_upsert(_input(space.org, POLICY, TEXT))
    set_query_tag("")
    assert await _statements(connected, f"{tag}-free") == {"suites": 1, "results": 0}
    assert await _statements(connected, f"{tag}-covered") == {"suites": 1, "results": 1}

    # The added median: the same writes with the read answering "not covered",
    # interleaved.
    wired = suite_checks.for_documents

    async def not_covered(*_a: Any, **_kw: Any) -> dict[Any, Any]:
        return {}

    timed: dict[bool, list[float]] = {True: [], False: []}
    for n in range(80):
        real = n % 2 == 0
        monkeypatch.setattr(suite_checks, "for_documents", wired if real else not_covered)
        started = time.perf_counter()
        await writes.handle_knowledge_upsert(free(n))
        timed[real].append((time.perf_counter() - started) * 1000)
    monkeypatch.setattr(suite_checks, "for_documents", wired)
    with_read, without = statistics.median(timed[True]), statistics.median(timed[False])
    added = with_read - without
    print(
        f"knowledge.upsert p50 with the suite read {with_read:.1f} ms, without "
        f"{without:.1f} ms, added {added:.1f} ms"
    )
    assert added <= 20 * settings.latency_budget_multiplier, json.dumps(timed)
