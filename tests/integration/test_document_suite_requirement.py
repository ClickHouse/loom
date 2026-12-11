"""Where a regression suite is required, every write of new text under a document
address the suite covers is refused with 409 `CHECKS_REQUIRED` until the suite holds
satisfied checks for that exact title and text, against a running server: an upsert, an
add, a title change, a restore, a bulk add and a move. A write that stores no new text
(the same text again, a tag or description change, a delete) is written, and a refused
write stores nothing.

Every call carries a token: a writer bot writes documents, and a runner bot with
`admin` publishes the suite and records results. The runner is scripted: every case
passes. No model is called.

Skips without LOOM_BASE_URL (tests/integration/conftest.py). The server may enforce auth
or not; the in-process cases run under the authority this process is configured for.
"""

from __future__ import annotations

import base64
import json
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
from server.core import pg
from server.core.ch import get_client, set_query_tag
from server.core.errors import ChecksRequiredError
from server.core.hashing import sha256_document_text
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import suite_checks, writes
from server.settings import settings
from tests.integration._resources import unique_org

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

    def record(self, uri: str, sha: str) -> None:
        """The scripted runner: every case of the current revision passes for the text
        `sha` of the document at `uri`."""
        head = self.call("knowledge.suites.get", {"suite": SUITE}, "runner")
        body = {
            "suite": SUITE,
            "revision": head["revision"],
            "source_uri": uri,
            "content_sha256": sha,
            "outcomes": [{"case_id": c["case_id"], "candidate": "pass"} for c in head["cases"]],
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
