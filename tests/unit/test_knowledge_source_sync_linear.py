"""The sync turn of a tracker project's documents
(server/knowledge/app/source_sync_linear.py) over the in-memory registry and
document store of test_knowledge_source_sync and a GraphQL API answered by a mock
transport: what a turn lists, fetches, writes and retires, and how each failure is
told apart. Every response is written here; none is a recording of real content."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.clients import linear
from server.core.secrets_at_rest import seal
from server.knowledge.app import source_sync, source_sync_linear
from server.knowledge.domain.source_passes import LISTED_ITEMS, KindProgress, kind_progress
from server.knowledge.domain.sources import (
    BUDGET_UNAVAILABLE,
    SYNC_WORKER_ACTOR,
    items_from_config,
    sync_shown,
)
from server.knowledge.store import sources as source_store
from server.settings import settings
from tests.unit.test_knowledge_source_sync import _detail, _source, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.upstream_budget_fake import FakeBudgets

PROJECT = "0b6d7a52-1c1e-4c2b-9a4e-5d0f3b1e2a01"
OTHER = "7e3f9c10-8a2b-4d5e-b6f7-0123456789ab"
KEY = "lin_api_unit-test-key"


def _doc_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def _node(n: int, updated: str, *, title: str = "") -> dict[str, Any]:
    title = title or f"Design {n}"
    slug = title.lower().replace(" ", "-")
    return {
        "id": _doc_id(n),
        "title": title,
        "updatedAt": updated,
        "url": f"https://tracker.example.com/acme/document/{slug}-{n}?ref=x",
    }


class _Tracker:
    """A project's documents as the GraphQL API answers them, two to a page."""

    page = 2

    def __init__(self) -> None:
        self.projects: dict[str, list[dict[str, Any]]] = {PROJECT: [], OTHER: []}
        self.requests: list[dict[str, Any]] = []
        self.headers: list[str] = []
        # Answers that override the store's, by operation name or document id.
        self.answers: dict[str, Any] = {}
        # Document id -> its lookup answer (trashed, archivedAt, project).
        self.states: dict[str, dict[str, Any]] = {}

    def fetches(self, document_id: str = "") -> int:
        return sum(
            1
            for r in self.requests
            if r["op"] == "Document" and (not document_id or r["variables"]["id"] == document_id)
        )

    def answer(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        op = body["query"].split("query ", 1)[1].split("(", 1)[0]
        variables = body["variables"]
        self.requests.append({"op": op, "variables": variables})
        self.headers.append(request.headers["authorization"])
        for key in (op, variables.get("id")):
            if key in self.answers:
                answer = self.answers[key]
                return answer(request) if callable(answer) else answer
        if op == "ProjectDocuments":
            nodes = self.projects.get(variables["id"])
            if nodes is None:
                return _not_found("Project")
            start = int(variables.get("after") or 0)
            page = nodes[start : start + self.page]
            more = start + self.page < len(nodes)
            info = {"hasNextPage": more, "endCursor": str(start + self.page) if more else None}
            data = {"id": variables["id"], "documents": {"nodes": page, "pageInfo": info}}
            return httpx.Response(200, json={"data": {"project": data}})
        if op == "Document":
            node = self._find(variables["id"])
            if node is None:
                return _not_found("Document")
            content = f"# {node['title']}\n\nWe keep the hash join.\n"
            return httpx.Response(200, json={"data": {"document": {**node, "content": content}}})
        if op == "DocumentState":
            if variables["id"] in self.states:
                state = self.states[variables["id"]]
                return httpx.Response(200, json={"data": {"document": state}})
            return _not_found("Document")
        return httpx.Response(400)

    def _find(self, document_id: str) -> dict[str, Any] | None:
        for nodes in self.projects.values():
            for node in nodes:
                if node["id"] == document_id:
                    return node
        return None


def _not_found(entity: str) -> httpx.Response:
    error = {
        "message": "Entity not found",
        "extensions": {
            "type": "invalid input",
            "userPresentableMessage": f"Could not find referenced {entity}.",
        },
    }
    return httpx.Response(400, json={"errors": [error], "data": None})


def _graphql_error(status: int, code: str, message: str = "x") -> httpx.Response:
    error = {"message": message, "extensions": {"code": code}}
    return httpx.Response(status, json={"errors": [error], "data": None})


def _linear_source(**kw: Any) -> Any:
    """The harness's source, of this kind."""
    config = kw.pop("config", {"project_ids": [PROJECT, OTHER]})
    fields = {
        "kind": "linear",
        "config": config,
        "items": items_from_config("linear", config),
        "credential_enc": seal("knowledge_sources.credential", KEY),
        **kw,
    }
    return dataclasses.replace(_source(), **fields)


@pytest.fixture
def tracker(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Tracker:
    t = _Tracker()
    client = httpx.AsyncClient(transport=httpx.MockTransport(t.answer))
    monkeypatch.setattr(linear, "get_client", lambda: client)
    monkeypatch.setattr(linear, "PAGE_PACE_S", 0.0)
    world.sources = [_linear_source()]
    return t


def _sync(**kw: Any) -> source_sync.PassResult:
    return asyncio.run(source_sync.run_sync(**kw))


def test_a_turn_writes_every_project_s_documents_across_pages(
    world: _World, tracker: _Tracker
) -> None:
    tracker.projects[PROJECT] = [_node(n, f"2026-01-0{n}T00:00:00.000Z") for n in (1, 2, 3)]
    tracker.projects[OTHER] = [_node(4, "2026-01-04T00:00:00.000Z")]
    result = _sync()
    assert result.changed == 4 and result.failed == 0
    listings = [r for r in tracker.requests if r["op"] == "ProjectDocuments"]
    assert [r["variables"].get("after") for r in listings] == [None, "2", None]
    # The key goes as it is, never as a bearer token.
    assert set(tracker.headers) == {KEY}
    # Newest first: the oldest document is written last.
    written = [inp.metadata["ingested_from"] for inp, _ in world.upserts]
    assert written == [_doc_id(n) for n in (4, 3, 2, 1)]
    inp, actor = world.upserts[-1]
    assert actor == SYNC_WORKER_ACTOR and inp.source_class == "imported"
    assert inp.source_uri == "https://tracker.example.com/acme/document/design-1-1"
    assert inp.title == "Design 1" and inp.description == "We keep the hash join."
    assert inp.tags == ["source-kind:design_doc", "source:decks", "repo:abc"]
    assert inp.metadata == {
        "source_kind": "linear",
        "source_name": "decks",
        "source_revision": "2026-01-01T00:00:00.000Z",
        "ingested_from": _doc_id(1),
        "ingested_format": "markdown",
    }
    assert inp.original_bytes_b64 is None
    detail = _detail(world)
    assert detail["status"] == "ok" and detail["documents_seen"] == 4
    assert world.states["decks"]["state_value"] == "2026-01-04T00:00:00.000Z"


def test_a_document_carries_its_creation_time_and_creator(world: _World, tracker: _Tracker) -> None:
    created = {"createdAt": "2025-12-01T10:00:00.000Z"}
    tracker.projects[PROJECT] = [
        {**_node(1, "2026-01-01T00:00:00.000Z"), **created, "creator": {"displayName": "Ann"}},
        # A deleted or integration creator comes as null.
        {**_node(2, "2026-01-02T00:00:00.000Z"), **created, "creator": None},
    ]
    _sync()
    by_uri = {inp.source_uri: inp.metadata for inp, _ in world.upserts}
    first = by_uri["https://tracker.example.com/acme/document/design-1-1"]
    assert first["source_created_at"] == "2025-12-01T10:00:00+00:00"
    assert first["source_author"] == "Ann"
    second = by_uri["https://tracker.example.com/acme/document/design-2-2"]
    assert second["source_created_at"] == "2025-12-01T10:00:00+00:00"
    assert "source_author" not in second


def test_an_unchanged_document_is_not_fetched_and_a_changed_one_is(
    world: _World, tracker: _Tracker
) -> None:
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    tracker.projects[OTHER] = [_node(2, "2026-01-02T00:00:00.000Z")]
    _sync()
    tracker.requests.clear()
    tracker.projects[OTHER] = [_node(2, "2026-02-01T00:00:00.000Z")]
    result = _sync()
    assert result.changed == 1
    assert tracker.fetches(_doc_id(1)) == 0 and tracker.fetches(_doc_id(2)) == 1


def test_a_document_marked_for_a_fetch_is_fetched_and_written_again_at_its_revision(
    world: _World, tracker: _Tracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy a changed strip rule left without text is marked as the turn reads every
    copy (`source_sync.mark_refetch`): it is fetched and written again though the tracker
    shows the same revision, and an unmarked one is not."""
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    tracker.projects[OTHER] = [_node(2, "2026-01-02T00:00:00.000Z")]
    _sync()
    tracker.requests.clear()
    written = len(world.upserts)

    async def marked(src: Any, copies: list[dict[str, str]]) -> None:
        for c in copies:
            if c["file_id"] == _doc_id(1):
                c["boilerplate_refetch"] = "1"

    monkeypatch.setattr(source_sync, "mark_refetch", marked)
    _sync()
    assert tracker.fetches(_doc_id(1)) == 1 and tracker.fetches(_doc_id(2)) == 0
    assert [inp.source_uri for inp, _ in world.upserts[written:]] == [
        "https://tracker.example.com/acme/document/design-1-1"
    ]


def test_a_renamed_document_moves_to_its_new_address(world: _World, tracker: _Tracker) -> None:
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    _sync()
    tracker.projects[PROJECT] = [_node(1, "2026-01-05T00:00:00.000Z", title="Planner")]
    result = _sync()
    assert result.changed == 1 and result.removed == 1
    assert list(world.docs) == ["https://tracker.example.com/acme/document/planner-1"]


@pytest.mark.parametrize(
    "state, retired",
    [
        (None, True),  # the lookup finds nothing
        ({"id": "x", "trashed": True, "project": {"id": PROJECT}}, True),
        ({"id": "x", "archivedAt": "2026-01-09T00:00:00.000Z", "project": {"id": PROJECT}}, True),
        ({"id": "x", "project": {"id": "11111111-2222-4333-8444-555555555555"}}, True),
        ({"id": "x", "project": None}, True),
        # Missed by the list, but the tracker still has it in the project.
        ({"id": "x", "trashed": False, "project": {"id": OTHER}}, False),
    ],
)
def test_a_document_missing_from_a_complete_list_is_retired_only_once_the_lookup_agrees(
    world: _World, tracker: _Tracker, state: dict[str, Any] | None, retired: bool
) -> None:
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    tracker.projects[OTHER] = [_node(2, "2026-01-02T00:00:00.000Z")]
    _sync()
    tracker.projects[OTHER] = []
    if state is not None:
        tracker.states[_doc_id(2)] = state
    result = _sync()
    assert result.removed == (1 if retired else 0)
    assert (len(world.docs) == 1) is retired
    deletes = [a for a in world.audits if a["event"] == "knowledge.delete"]
    assert len(deletes) == (1 if retired else 0)
    if retired:
        assert deletes[0]["actor"] == SYNC_WORKER_ACTOR


def test_a_project_the_key_cannot_see_retires_nothing(world: _World, tracker: _Tracker) -> None:
    """Fails when a project whose list was refused retires a document or counts as one
    the turn listed whole (`listed_items`, the listing's progress)."""
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    tracker.projects[OTHER] = [_node(2, "2026-01-02T00:00:00.000Z")]
    _sync()
    stamp = world.states["decks"]["state_value"]
    assert _detail(world)[LISTED_ITEMS] == [f"project:{PROJECT}", f"project:{OTHER}"]
    del tracker.projects[OTHER]  # the key lost the project: its list is refused
    tracker.projects[PROJECT].append(_node(3, "2026-01-03T00:00:00.000Z"))
    result = _sync()
    assert result.removed == 0 and result.changed == 1 and len(world.docs) == 3
    detail = _detail(world)
    # The project's failure is its own: the turn ends ok, incomplete.
    assert detail["status"] == "ok"
    assert detail["error"] == source_sync.TurnMark.CONTAINER_FAILED
    assert detail["containers"][OTHER]["health"] == "failing"
    assert detail["containers"][OTHER]["error"] == "not_found"
    assert detail["containers"][PROJECT]["health"] == "ok"
    assert detail[LISTED_ITEMS] == [f"project:{PROJECT}"]
    assert kind_progress(world.sources[0], detail) == KindProgress(1, 2)
    assert world.states["decks"]["state_value"] == stamp
    assert not [r for r in tracker.requests if r["op"] == "DocumentState"]


@pytest.mark.parametrize(
    "answer",
    [
        _graphql_error(400, "RATELIMITED", "Rate limit exceeded"),
        _graphql_error(200, "RATELIMITED"),
        httpx.Response(429, text="slow down"),
    ],
)
def test_a_rate_limit_in_any_shape_ends_the_turn(
    world: _World, tracker: _Tracker, answer: httpx.Response
) -> None:
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    _sync()
    tracker.projects[PROJECT] = []
    tracker.answers["ProjectDocuments"] = answer
    result = _sync()
    assert result.removed == 0 and len(world.docs) == 1
    detail = _detail(world)
    assert detail["status"] == "rate_limited" and detail["error"] == "rate_limited"


def test_a_rate_limit_on_a_fetch_stops_the_turn(world: _World, tracker: _Tracker) -> None:
    tracker.projects[PROJECT] = [_node(n, f"2026-01-0{n}T00:00:00.000Z") for n in (1, 2)]
    # The newer document is fetched first.
    tracker.answers[_doc_id(2)] = _graphql_error(400, "RATELIMITED")
    result = _sync()
    assert result.changed == 0 and tracker.fetches(_doc_id(1)) == 0
    assert _detail(world)["status"] == "rate_limited"
    assert world.states["decks"]["state_value"] == ""


def test_a_refused_key_is_the_turn_s_credential(world: _World, tracker: _Tracker) -> None:
    tracker.answers["ProjectDocuments"] = _graphql_error(400, "AUTHENTICATION_ERROR")
    _sync()
    detail = _detail(world)
    assert detail["status"] == "credential_invalid"
    assert detail["error"] == f"project {PROJECT}: credential_refused"


def test_an_answer_with_any_error_is_no_list(world: _World, tracker: _Tracker) -> None:
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    tracker.projects[OTHER] = [_node(2, "2026-01-02T00:00:00.000Z")]
    _sync()
    # Some data and an error: the list may be missing documents.
    partial = {
        "data": {"project": {"id": OTHER, "documents": {"nodes": [], "pageInfo": {}}}},
        "errors": [{"message": "x", "extensions": {"type": "internal error"}}],
    }
    tracker.answers["ProjectDocuments"] = httpx.Response(200, json=partial)
    result = _sync()
    assert result.removed == 0 and len(world.docs) == 2
    assert _detail(world)["error"] == f"project {PROJECT}: graphql_internal_error"


def test_a_next_page_without_a_cursor_is_no_list(world: _World, tracker: _Tracker) -> None:
    info = {"hasNextPage": True, "endCursor": None}
    page = {"data": {"project": {"id": PROJECT, "documents": {"nodes": [], "pageInfo": info}}}}
    tracker.answers["ProjectDocuments"] = httpx.Response(200, json=page)
    _sync()
    assert _detail(world)["error"] == f"project {PROJECT}: no_cursor"


def test_a_next_page_with_the_same_cursor_is_no_list(world: _World, tracker: _Tracker) -> None:
    info = {"hasNextPage": True, "endCursor": "c1"}
    page = {"data": {"project": {"id": PROJECT, "documents": {"nodes": [], "pageInfo": info}}}}
    tracker.answers["ProjectDocuments"] = httpx.Response(200, json=page)
    _sync()
    assert _detail(world)["error"] == f"project {PROJECT}: no_cursor"
    listings = [r for r in tracker.requests if r["op"] == "ProjectDocuments"]
    assert [r["variables"].get("after") for r in listings][:2] == [None, "c1"]


def test_a_page_without_page_info_is_no_list(world: _World, tracker: _Tracker) -> None:
    page = {"data": {"project": {"id": PROJECT, "documents": {"nodes": []}}}}
    tracker.answers["ProjectDocuments"] = httpx.Response(200, json=page)
    _sync()
    assert _detail(world)["error"] == f"project {PROJECT}: invalid_connection"


def test_one_document_s_failure_waits_for_that_document_alone(
    world: _World, tracker: _Tracker
) -> None:
    tracker.projects[PROJECT] = [_node(n, f"2026-01-0{n}T00:00:00.000Z") for n in (1, 2)]
    tracker.answers[_doc_id(1)] = httpx.Response(502)
    first = _sync()
    assert first.changed == 1 and len(world.docs) == 1
    detail = _detail(world)
    assert detail["status"] == "failed" and detail["error"] == f"document {_doc_id(1)}: http_502"
    assert world.states["decks"]["state_value"] == ""
    _sync()
    third = _sync()
    # Three passes on the same revision: given up, and the stamp moves.
    assert third.unconverted == 1
    assert _detail(world)["unconverted_reasons"] == {"http_502": 1}
    assert world.states["decks"]["state_value"] == "2026-01-02T00:00:00.000Z"
    tracker.requests.clear()
    _sync()
    assert tracker.fetches(_doc_id(1)) == 0


def test_a_document_over_the_size_bound_is_given_up_at_once(
    world: _World, tracker: _Tracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_sync_max_file_bytes", 64)
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    result = _sync()
    assert result.unconverted == 1 and not world.docs
    assert _detail(world)["unconverted_reasons"] == {"too_large": 1}
    assert _detail(world)["status"] == "ok"
    tracker.requests.clear()
    _sync()
    assert tracker.fetches() == 0
    # A new revision is tried again.
    monkeypatch.setattr(settings, "knowledge_source_sync_max_file_bytes", 10**6)
    tracker.projects[PROJECT] = [_node(1, "2026-01-02T00:00:00.000Z")]
    assert _sync().changed == 1


def test_a_document_another_writer_holds_is_not_fetched(world: _World, tracker: _Tracker) -> None:
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    uri = "https://tracker.example.com/acme/document/design-1-1"
    world.docs[uri] = {"actor": "alice", "tags": [], "metadata": {}}
    result = _sync()
    assert result.skipped == 1 and tracker.fetches() == 0
    assert world.docs[uri]["actor"] == "alice"


def test_the_document_bound_cuts_the_turn(
    world: _World, tracker: _Tracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 2)
    tracker.projects[PROJECT] = [_node(n, f"2026-01-0{n}T00:00:00.000Z") for n in (1, 2, 3)]
    first = _sync()
    assert first.changed == 2 and first.cut
    assert world.states["decks"]["state_value"] == ""
    second = _sync()
    assert second.changed == 1 and _detail(world)["error"] == ""


def test_a_project_source_at_its_bound_writes_no_new_document(
    world: _World, tracker: _Tracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_max_documents", 2)
    tracker.projects[PROJECT] = [_node(n, f"2026-01-0{n}T00:00:00.000Z") for n in (1, 2, 3)]
    result = _sync()
    assert result.changed == 2 and not result.cut
    assert _detail(world)["error"] == "too_many_documents: 1 new files past 2"


def test_a_credential_that_no_longer_opens_calls_nothing(world: _World, tracker: _Tracker) -> None:
    world.sources = [_linear_source(credential_enc="not-sealed")]
    _sync()
    assert _detail(world)["status"] == "credential_invalid" and not tracker.requests


def _two_synced(tracker: _Tracker) -> None:
    """Documents 1 and 2 synced, then document 2 dropped from its project's list."""
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    tracker.projects[OTHER] = [_node(2, "2026-01-02T00:00:00.000Z")]
    _sync()
    tracker.projects[OTHER] = []


def _lookups(tracker: _Tracker) -> int:
    return sum(1 for r in tracker.requests if r["op"] == "DocumentState")


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"data": {}}),
        httpx.Response(200, json={"data": {"document": None}}),
        httpx.Response(503),
        _graphql_error(400, "FORBIDDEN"),
        _graphql_error(200, "INTERNAL_ERROR"),
    ],
)
def test_a_lookup_that_does_not_say_not_found_retires_nothing(
    world: _World, tracker: _Tracker, answer: httpx.Response
) -> None:
    _two_synced(tracker)
    tracker.answers["DocumentState"] = answer
    result = _sync()
    assert _lookups(tracker) == 1
    assert result.removed == 0 and len(world.docs) == 2
    assert _detail(world)["status"] == "ok"


@pytest.mark.parametrize(
    "answer, status",
    [
        (_graphql_error(400, "RATELIMITED"), "rate_limited"),
        (httpx.Response(429), "rate_limited"),
        (_graphql_error(400, "AUTHENTICATION_ERROR"), "credential_invalid"),
        (httpx.Response(401), "credential_invalid"),
    ],
)
def test_a_rate_limit_or_a_refused_key_on_a_lookup_stops_the_retiring(
    world: _World, tracker: _Tracker, answer: httpx.Response, status: str
) -> None:
    tracker.projects[PROJECT] = [_node(n, f"2026-01-0{n}T00:00:00.000Z") for n in (1, 2, 3)]
    _sync()
    tracker.projects[PROJECT] = []
    tracker.answers["DocumentState"] = answer
    result = _sync()
    assert _lookups(tracker) == 1  # the first lookup stops the others
    assert result.removed == 0 and len(world.docs) == 3
    assert _detail(world)["status"] == status


def test_a_stored_document_with_no_usable_id_is_never_looked_up_or_retired(
    world: _World, tracker: _Tracker
) -> None:
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    uri = "https://tracker.example.com/acme/document/kept-9"
    world.docs[uri] = {
        "actor": SYNC_WORKER_ACTOR,
        "tags": ["source:decks"],
        "metadata": {"ingested_from": "not-an-id", "source_revision": "x"},
    }
    result = _sync()
    assert result.removed == 0 and uri in world.docs and _lookups(tracker) == 0


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"data": {}}),
        httpx.Response(200, json={"data": {"document": None}}),
    ],
)
def test_a_fetch_answered_without_the_document_waits(
    world: _World, tracker: _Tracker, answer: httpx.Response
) -> None:
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    tracker.answers["Document"] = answer
    result = _sync()
    assert result.changed == 0 and result.unconverted == 0
    detail = _detail(world)
    assert detail["status"] == "failed" and detail["error"] == f"document {_doc_id(1)}: no_document"
    assert detail["file_waits"][_doc_id(1)][1] == 1


def test_a_refused_fetch_is_given_up_at_once_and_an_internal_error_waits(
    world: _World, tracker: _Tracker
) -> None:
    tracker.projects[PROJECT] = [_node(n, f"2026-01-0{n}T00:00:00.000Z") for n in (1, 2, 3, 4)]
    tracker.answers[_doc_id(1)] = _graphql_error(200, "FORBIDDEN")
    tracker.answers[_doc_id(4)] = _graphql_error(400, "FORBIDDEN")
    tracker.answers[_doc_id(2)] = _graphql_error(200, "INTERNAL_ERROR")
    # The tracker answers its internal errors with a 400 too: the type decides.
    tracker.answers[_doc_id(3)] = _graphql_error(400, "INTERNAL_ERROR")
    result = _sync()
    assert result.unconverted == 2
    detail = _detail(world)
    assert detail["unconverted_reasons"] == {"graphql_forbidden": 2}
    assert detail["status"] == "failed"
    # Newest first: the turn's first plain failure is the newer internal error.
    assert detail["error"] == f"document {_doc_id(3)}: graphql_internal_error"
    tracker.requests.clear()
    _sync()
    assert tracker.fetches(_doc_id(1)) == 0 and tracker.fetches(_doc_id(4)) == 0
    assert tracker.fetches(_doc_id(2)) == 1 and tracker.fetches(_doc_id(3)) == 1
    assert _detail(world)["file_waits"][_doc_id(3)][1:] == [2, "graphql_internal_error"]


@pytest.mark.parametrize(
    ("answer", "reason"),
    [(_graphql_error(502, "INTERNAL_ERROR"), "http_502"), (httpx.Response(503), "http_503")],
    ids=["typed", "untyped"],
)
def test_a_tracker_5xx_waits_as_the_upstream_s_whatever_its_error_type(
    world: _World, tracker: _Tracker, monkeypatch: pytest.MonkeyPatch, answer: Any, reason: str
) -> None:
    """A 5xx is the tracker not answering, with a GraphQL error type or none: the wait
    records `http_<status>`, which reads back as the upstream's, so the turn asks the
    upstream and, as it answers here, charges the document with class `dependency`."""
    from server.knowledge.app import dependency_checks
    from server.knowledge.domain import failures

    asked: list[str] = []

    async def down(dep: str, **_: Any) -> bool:
        asked.append(dep)
        return False

    monkeypatch.setattr(dependency_checks, "down", down)
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    tracker.answers[_doc_id(1)] = answer
    _sync()
    assert _detail(world)["file_waits"][_doc_id(1)][1:] == [1, reason]
    assert asked == ["upstream"] and failures.reason_class(reason) == "dependency"


def test_the_key_and_the_tracker_s_text_never_reach_the_state(
    world: _World, tracker: _Tracker
) -> None:
    tracker.projects[PROJECT] = [_node(n, f"2026-01-0{n}T00:00:00.000Z") for n in (1, 2)]
    echo = f"bad key {KEY} for Roadmap"
    tracker.answers[_doc_id(1)] = _graphql_error(200, "FORBIDDEN", echo)
    tracker.answers[_doc_id(2)] = _graphql_error(502, "INTERNAL_ERROR", echo)
    _sync()
    assert tracker.fetches(_doc_id(1)) == 1 and tracker.fetches(_doc_id(2)) == 1
    state = json.dumps(world.states["decks"])
    assert KEY not in state and "Roadmap" not in state
    # The list refused for the key, with the key in the tracker's text.
    tracker.answers[OTHER] = _graphql_error(400, "AUTHENTICATION_ERROR", echo)
    _sync()
    assert _detail(world)["status"] == "credential_invalid"
    state = json.dumps(world.states["decks"])
    assert KEY not in state and "Roadmap" not in state


def test_list_pages_are_paced(
    world: _World, tracker: _Tracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    slept: list[float] = []

    async def _sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(linear, "PAGE_PACE_S", 0.5)
    monkeypatch.setattr(linear, "pause", _sleep)
    tracker.projects[PROJECT] = [_node(n, f"2026-01-0{n}T00:00:00.000Z") for n in (1, 2, 3, 4, 5)]
    _sync()
    assert slept == [0.5, 0.5]  # three pages of the first project, one of the other


def test_an_untyped_403_on_a_fetch_is_given_up_at_once(world: _World, tracker: _Tracker) -> None:
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    tracker.answers[_doc_id(1)] = httpx.Response(403)
    result = _sync()
    assert result.unconverted == 1 and _detail(world)["status"] == "ok"
    assert _detail(world)["unconverted_reasons"] == {"http_403": 1}
    tracker.requests.clear()
    _sync()
    assert tracker.fetches(_doc_id(1)) == 0


def test_an_address_taken_during_the_fetch_is_counted_skipped(
    world: _World, tracker: _Tracker
) -> None:
    """The address is free when the project is listed; a person writes there while the
    document is fetched. The write step reads the address again and leaves theirs."""
    node = _node(1, "2026-01-01T00:00:00.000Z")
    tracker.projects[PROJECT] = [node]
    uri = "https://tracker.example.com/acme/document/design-1-1"

    def _fetch(request: httpx.Request) -> httpx.Response:
        world.docs[uri] = {"actor": "human:ann", "tags": [], "metadata": {}}
        document = {**node, "content": "# Design 1\n\nWe keep the hash join.\n"}
        return httpx.Response(200, json={"data": {"document": document}})

    tracker.answers[_doc_id(1)] = _fetch
    result = _sync()
    assert world.upserts == []
    assert world.docs[uri]["actor"] == "human:ann"
    assert (result.skipped, result.changed) == (1, 0)


def test_a_quiet_turn_sends_the_stated_number_of_requests(world: _World, tracker: _Tracker) -> None:
    """Fails when a quiet turn of a shared project source (two projects of one document
    each) sends more or fewer requests than tests/unit/source_quiet_turns.py and the
    page state."""
    from tests.unit.source_quiet_turns import by_name

    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    tracker.projects[OTHER] = [_node(2, "2026-01-02T00:00:00.000Z")]
    first = _sync()
    assert (first.changed, _detail(world)["status"]) == (2, "ok")
    # As a turn that ends ok leaves it where the upstream names its organization
    # (`overlap.after_turn`), which this fake does not: a quiet turn asks for none.
    world.sources = [dataclasses.replace(world.sources[0], tenant_key="linear:org-1")]
    tracker.requests.clear()
    world.upserts.clear()
    quiet = _sync()
    assert (quiet.changed, quiet.removed, world.upserts) == (0, 0, [])
    assert len(tracker.requests) == by_name("linear").requests


def test_a_turn_whose_budget_store_is_down_sends_nothing(
    world: _World, tracker: _Tracker, upstream_budgets: FakeBudgets
) -> None:
    """The store-down case of each kind's turn lives beside its fixture, as its quiet turn
    does: the first page's draw raises, and the turn ends with that reason."""
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    upstream_budgets.down = True
    _sync()
    assert tracker.requests == [] and world.upserts == []
    detail = _detail(world)
    assert (detail["status"], detail["paused_until"]) == (BUDGET_UNAVAILABLE, "")
    assert detail["status"] in source_store.PASSED_STATUSES  # the failing-sources read skips it


def test_a_write_that_meets_mirror_readiness_not_green_waits_unrecorded(
    world: _World, tracker: _Tracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Readiness that turns not green in a connected source's commit guard
    (`connected_accounts.NotServing`, a ValidationError) is a wait, never the write's
    refusal: the turn ends with its sync state as it was, nothing given up, and the next
    pass writes the document."""
    from server.knowledge.app import connected_accounts

    real = source_sync.write_document

    async def _not_serving(*a: Any, **kw: Any) -> bool:
        raise connected_accounts.NotServing()

    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    monkeypatch.setattr(source_sync, "write_document", _not_serving)
    result = _sync()
    assert result.unconverted == 0 and world.states == {} and not world.docs
    monkeypatch.setattr(source_sync, "write_document", real)
    assert _sync().changed == 1 and len(world.docs) == 1


# ---- each project as a container --------------------------------------------------------

THIRD = "5c1d2e3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    """When a turn's listing starts, as the turn reads it; a test moves it."""
    now = [datetime(2026, 3, 1, 9, 0, tzinfo=UTC)]
    monkeypatch.setattr(source_sync_linear, "utc_now", lambda: now[0])
    return now


def _later(clock: list[datetime]) -> datetime:
    """An hour on: the next turn's listing start."""
    clock[0] += timedelta(hours=1)
    return clock[0]


def _three_projects(world: _World, tracker: _Tracker) -> None:
    world.sources = [_linear_source(config={"project_ids": [PROJECT, OTHER, THIRD]})]
    tracker.projects[PROJECT] = [_node(1, "2026-01-01T00:00:00.000Z")]
    tracker.projects[OTHER] = [_node(2, "2026-01-02T00:00:00.000Z")]
    tracker.projects[THIRD] = [_node(3, "2026-01-03T00:00:00.000Z")]


def _synced(world: _World) -> dict[str, datetime]:
    """Each project's synced-through time."""
    return {
        cid: datetime.fromisoformat(entry["synced_through"])
        for cid, entry in _detail(world)["containers"].items()
    }


def test_container_cursors_a_failing_project_holds_only_itself(
    world: _World, tracker: _Tracker, clock: list[datetime]
) -> None:
    _three_projects(world, tracker)
    _sync()
    first = _synced(world)
    stamp = world.states["decks"]["state_value"]
    nodes = tracker.projects.pop(OTHER)  # the key lost the project: its list is refused
    tracker.projects[PROJECT] = []  # dropped from the list: not retired while one failed
    listed = _later(clock)
    result = _sync()
    detail = _detail(world)
    assert (detail["status"], result.removed, len(world.docs)) == ("ok", 0, 3)
    assert detail["error"] == source_sync.TurnMark.CONTAINER_FAILED
    assert world.states["decks"]["state_value"] == stamp
    entries, second = detail["containers"], _synced(world)
    assert (entries[OTHER]["health"], entries[OTHER]["error"]) == ("failing", "not_found")
    assert entries[OTHER]["name"] == OTHER  # the turn reads no project name
    assert second[OTHER] == first[OTHER]
    for cid in (PROJECT, THIRD):
        assert (entries[cid]["health"], second[cid]) == ("ok", listed)
    # The project read again advances, and with every list whole the dropped document
    # is retired.
    tracker.projects[OTHER] = nodes
    listed = _later(clock)
    assert _sync().removed == 1
    assert _detail(world)["containers"][OTHER]["health"] == "ok"
    assert _synced(world)[OTHER] == listed


def test_container_cursors_every_project_failing_fails_the_turn(
    world: _World, tracker: _Tracker
) -> None:
    _three_projects(world, tracker)
    tracker.projects.clear()
    tracker.answers[PROJECT] = httpx.Response(503)  # the first listed fails otherwise
    _sync()
    detail = _detail(world)
    assert detail["status"] == "failed"
    # The first project's client error, not a text of the turn's own.
    assert detail["error"] == f"project {PROJECT}: http_503"
    entries = detail["containers"]
    assert {cid: e["error"] for cid, e in entries.items()} == {
        PROJECT: "http_503",
        OTHER: "not_found",
        THIRD: "not_found",
    }


def test_container_cursors_a_document_given_up_is_named_under_its_project(
    world: _World, tracker: _Tracker, clock: list[datetime]
) -> None:
    _three_projects(world, tracker)
    _sync()
    read = _synced(world)
    # The document changes and its fetch fails: it waits, holding its project's time.
    tracker.projects[OTHER] = [_node(2, "2026-02-02T00:00:00.000Z")]
    tracker.answers[_doc_id(2)] = httpx.Response(502)
    times, starts = [], []
    for _ in range(3):  # given up on its third pass on the same revision
        starts.append(_later(clock))
        _sync()
        times.append(_synced(world))
    assert times[0][OTHER] == times[1][OTHER] == read[OTHER]
    assert times[1][PROJECT] == starts[1]  # the other projects advance meanwhile
    entry = _detail(world)["containers"][OTHER]
    assert (entry["failing_items"], entry["failing_item_ids"]) == (1, [_doc_id(2)])
    assert _detail(world)["containers"][PROJECT]["failing_items"] == 0
    # Given up, it holds its project back no more: the project's time moves again.
    assert times[2][OTHER] == starts[2]
    shown = sync_shown(world.sources[0], world.states["decks"]["detail"])
    listed = {c["id"]: c for c in shown["containers"]}
    assert listed[OTHER]["failing_item_ids"] == [_doc_id(2)]


def test_container_cursors_a_malformed_entry_is_dropped_and_logged_with_its_source(
    world: _World, tracker: _Tracker, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a malformed stored entry fails the turn, or is dropped without a log
    line naming the source that held it."""
    _three_projects(world, tracker)
    _sync()
    detail = _detail(world)
    detail["containers"][PROJECT] = "x"
    world.states["decks"]["detail"] = json.dumps(detail)
    with caplog.at_level(logging.INFO, logger="loom.knowledge.source_sync"):
        assert _sync().failed == 0
    assert "/decks: dropped 1 malformed container entries" in caplog.text
    assert _detail(world)["containers"][PROJECT]["health"] == "ok"
