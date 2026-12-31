"""An in-memory page store for the workspace source tests, answered over
`httpx.MockTransport` as the store's API answers: pages and their blocks, databases, data
sources and their rows, and the search, with a ledger of every request. The registry,
sync state and documents a turn reads and writes live here too (`Workspace.install`), and
the kind's committed verdict on person listing a test pins (`pin_person_listing`). Every
object is invented here; none is a recording of real content."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

import httpx
import pytest

from server.clients import notion
from server.code.app.index import repo_registry
from server.core import leases
from server.core.secrets_at_rest import seal
from server.knowledge.app import (
    catalog_tags,
    conformance,
    document_removals,
    source_sync,
    source_sync_notion,
    source_sync_notion_unshare,
    source_sync_notion_workspace,
    writes,
)
from server.knowledge.domain import native_proof
from server.knowledge.domain.native_proof import NativePersonListing
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import discussion_turns, documents
from server.memory.domain.provenance import pipeline_actor_var
from server.observability import audit
from server.settings import settings

ORG, NS = "acme", "eng-acme"
TOKEN = "ntn_integration_token_for_tests"
CREATED = "2026-01-01T00:00:00.000Z"
EDITED = "2026-01-02T00:00:00.000Z"
# Who created a page unless a test names someone.
AUTHOR = "e0000001-eeee-4eee-8eee-000000000001"

Answer = Callable[[httpx.Request], httpx.Response] | httpx.Response


def oid(n: int, family: str = "1") -> str:
    """A dashed id from a number, one hex digit `family` per kind of object."""
    return f"{n:08x}-{family * 4}-4{family * 3}-8{family * 3}-{n:012x}"


def at_workspace() -> dict[str, Any]:
    return {"type": "workspace", "workspace": True}


def under_page(page_id: str) -> dict[str, Any]:
    return {"type": "page_id", "page_id": page_id}


def under_block(block_id: str) -> dict[str, Any]:
    return {"type": "block_id", "block_id": block_id}


def paragraph(text: str) -> dict[str, Any]:
    rich = [{"type": "text", "plain_text": text, "annotations": {}, "href": None}]
    return {"type": "paragraph", "paragraph": {"rich_text": rich}, "has_children": False}


def pin_person_listing(
    monkeypatch: pytest.MonkeyPatch, listing: NativePersonListing | None
) -> None:
    """The page store's committed live verdict on `person_listing`, as a release ships it,
    None for none: the offers read it from the proof module, the observed add from
    conformance."""
    held = MappingProxyType({} if listing is None else {"notion": listing})
    monkeypatch.setattr(native_proof, "NATIVE_PERSON_LISTING", held)
    monkeypatch.setattr(conformance, "NATIVE_PERSON_LISTING", held)


def _title(text: str) -> dict[str, Any]:
    return {
        "Name": {
            "type": "title",
            "title": [{"type": "text", "plain_text": text, "annotations": {}, "href": None}],
        }
    }


def _parsed(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp)


class PageStore:
    """What the page store holds and answers, and each request it was sent."""

    def __init__(self) -> None:
        self.pages: dict[str, dict[str, Any]] = {}
        self.blocks: dict[str, list[dict[str, Any]]] = {}
        self.databases: dict[str, dict[str, Any]] = {}
        self.data_sources: dict[str, dict[str, Any]] = {}
        # Each block's parent, for GET /blocks/{id}.
        self.block_parents: dict[str, dict[str, Any]] = {}
        # Ids no longer shared with the integration: 404 everywhere, in no answer.
        self.unshared: set[str] = set()
        # Ids the search leaves out, though the store has them.
        self.unlisted: set[str] = set()
        self.search_incomplete = False
        # A person's own token -> the pages shared with them: such a token opens and lists
        # those alone (`share`); any other token is the integration's.
        self.shared: dict[str, set[str]] = {}
        # The search answers the integration whole objects too, as the store's mostly does.
        self.whole_search = False
        # A query matching more rows than this answers only these, incomplete; 0: never.
        self.window_rows = 0
        # A response, or a callable that answers, by request path, before anything else.
        self.answers: dict[str, Answer] = {}
        # (method, path, JSON body or {}) of every request, in order.
        self.ledger: list[tuple[str, str, dict[str, Any]]] = []

    # -- what the store holds --------------------------------------------------------

    def add_page(
        self,
        page_id: str,
        parent: dict[str, Any] | None = None,
        *,
        created: str = CREATED,
        edited: str = EDITED,
        creator: str = AUTHOR,
        title: str = "",
        url: str = "",
    ) -> dict[str, Any]:
        """A page; under a page, it is also a `child_page` block of that page."""
        found = {
            "object": "page",
            "id": page_id,
            "url": url or f"https://pages.example.com/{page_id.replace('-', '')}",
            "created_time": created,
            "last_edited_time": edited,
            "created_by": {"object": "user", "id": creator},
            "in_trash": False,
            "parent": parent or at_workspace(),
            "properties": _title(title or f"Page {page_id[:8]}"),
        }
        self.pages[page_id] = found
        if found["parent"].get("type") == "page_id":
            child = {"type": "child_page", "id": page_id, "child_page": {"title": "x"}}
            self._blocks_of(found["parent"]["page_id"]).append({**child, "has_children": True})
        return found

    def add_database(self, database_id: str, page_id: str, data_sources: list[str]) -> None:
        """A database inside a page (a `child_database` block of it) with its data sources."""
        self.databases[database_id] = {
            "object": "database",
            "id": database_id,
            "parent": under_page(page_id),
            "in_trash": False,
            "data_sources": [{"id": d, "name": "rows"} for d in data_sources],
        }
        block = {"type": "child_database", "id": database_id, "child_database": {"title": "x"}}
        self._blocks_of(page_id).append({**block, "has_children": True})
        for data_source_id in data_sources:
            self.data_sources[data_source_id] = {
                "object": "data_source",
                "id": data_source_id,
                "created_time": CREATED,
                "last_edited_time": EDITED,
                "in_trash": False,
                "parent": {"type": "database_id", "database_id": database_id},
                "database_parent": under_page(page_id),
            }

    def add_row(
        self, row_id: str, data_source_id: str, *, created: str = CREATED, **kw: Any
    ) -> dict[str, Any]:
        """A row of a data source: a page whose parent is the data source."""
        database_id = self.data_sources[data_source_id]["parent"]["database_id"]
        parent = {
            "type": "data_source_id",
            "data_source_id": data_source_id,
            "database_id": database_id,
        }
        return self.add_page(row_id, parent, created=created, **kw)

    def share(self, page_id: str, user_token: str) -> None:
        """Share a page with the person whose own token is `user_token`."""
        self.shared.setdefault(user_token, set()).add(page_id)

    def edit(self, page_id: str, edited: str, text: str = "") -> None:
        self.pages[page_id] = {**self.pages[page_id], "last_edited_time": edited}
        if text:
            kept = [b for b in self._blocks_of(page_id) if b["type"] != "paragraph"]
            self.blocks[page_id] = [paragraph(text), *kept]

    def _blocks_of(self, page_id: str) -> list[dict[str, Any]]:
        return self.blocks.setdefault(page_id, [paragraph(f"Text of {page_id[:8]}.")])

    # -- what the ledger says --------------------------------------------------------

    def paths(self, method: str = "") -> list[str]:
        return [p for m, p, _ in self.ledger if not method or m == method]

    def block_reads(self, page_id: str) -> int:
        """The first block page of `page_id` read: one a read of the page."""
        return sum(
            1
            for m, p, body in self.ledger
            if m == "GET" and p == f"/blocks/{page_id}/children" and not body
        )

    def queries(self, data_source_id: str) -> list[dict[str, Any]]:
        return [b for m, p, b in self.ledger if p == f"/data_sources/{data_source_id}/query"]

    # -- how it answers --------------------------------------------------------------

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        body = json.loads(request.content) if request.content else {}
        if request.method == "GET" and request.url.params.get("start_cursor"):
            body = {"start_cursor": request.url.params["start_cursor"]}
        self.ledger.append((request.method, path, body))
        if path in self.answers:
            given = self.answers[path]
            return given(request) if callable(given) else given
        parts = path.strip("/").split("/")
        person = self._person(request)
        if parts == ["search"]:
            return self._search(body, person)
        if len(parts) == 2 and parts[0] == "pages":
            return self._found(self.pages, parts[1], person)
        if len(parts) == 2 and parts[0] == "databases":
            return self._found(self.databases, parts[1], person)
        if len(parts) == 2 and parts[0] == "data_sources":
            return self._found(self.data_sources, parts[1], person)
        if len(parts) == 3 and parts[0] == "data_sources" and parts[2] == "query":
            return self._query(parts[1], body)
        if len(parts) == 3 and parts[0] == "blocks" and parts[2] == "children":
            return self._children(parts[1], request, person)
        if len(parts) == 2 and parts[0] == "blocks":
            parent = self.block_parents.get(parts[1])
            if parent is None or parts[1] in self.unshared:
                return httpx.Response(404)
            return httpx.Response(200, json={"object": "block", "id": parts[1], "parent": parent})
        return httpx.Response(404)

    def _person(self, request: httpx.Request) -> set[str] | None:
        """The pages a person's own token opens; None for the integration's token."""
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        return self.shared.get(token)

    def _opens(self, object_id: str, person: set[str] | None) -> bool:
        """Whether the token opens `object_id`: the integration's, what is still shared
        with it; a person's, what is shared with them. The store answers either 404."""
        return object_id not in self.unshared if person is None else object_id in person

    def _found(
        self, held: dict[str, dict[str, Any]], object_id: str, person: set[str] | None = None
    ) -> httpx.Response:
        found = held.get(object_id)
        if found is None or not self._opens(object_id, person):
            return httpx.Response(404, json={"object": "error", "code": "object_not_found"})
        return httpx.Response(200, json=found)

    def _children(
        self, block_id: str, request: httpx.Request, person: set[str] | None = None
    ) -> httpx.Response:
        if block_id in self.pages and not self._opens(block_id, person):
            return httpx.Response(404)
        if block_id in self.unshared:
            return httpx.Response(404)
        # A page's blocks, else a block's own children when a test gives them.
        blocks = (
            self._blocks_of(block_id) if block_id in self.pages else self.blocks.get(block_id, [])
        )
        start = int(request.url.params.get("start_cursor") or 0)
        size = int(request.url.params.get("page_size") or 100)
        return httpx.Response(200, json=self._paged(blocks, start, size))

    @staticmethod
    def _paged(found: list[dict[str, Any]], start: int, size: int, **more: Any) -> dict:
        page = found[start : start + size]
        after = start + size if start + size < len(found) else None
        return {
            "object": "list",
            "results": page,
            "has_more": after is not None,
            "next_cursor": str(after) if after is not None else None,
            **more,
        }

    def _status(self, incomplete: bool) -> dict[str, str]:
        return {"type": "incomplete" if incomplete else "complete"}

    def _search(self, body: dict[str, Any], person: set[str] | None = None) -> httpx.Response:
        wanted = body["filter"]["value"]
        held = self.pages if wanted == "page" else self.data_sources
        found = [
            # A search may answer the integration partial objects: the id and little
            # else. A person's search answers whole ones.
            dict(o)
            if person is not None or self.whole_search
            else {
                "object": wanted,
                "id": o["id"],
                "last_edited_time": o["last_edited_time"],
                "parent": o.get("parent"),
                **({"database_parent": o["database_parent"]} if wanted != "page" else {}),
            }
            for o in held.values()
            if self._opens(o["id"], person) and o["id"] not in self.unlisted
        ]
        found.sort(key=lambda o: (o["last_edited_time"], o["id"]), reverse=True)
        start = int(body.get("start_cursor") or 0)
        status = self._status(self.search_incomplete)
        return httpx.Response(
            200, json=self._paged(found, start, body["page_size"], request_status=status)
        )

    def _query(self, data_source_id: str, body: dict[str, Any]) -> httpx.Response:
        if data_source_id not in self.data_sources or data_source_id in self.unshared:
            return httpx.Response(404, json={"object": "error", "code": "object_not_found"})
        tests = body.get("filter") or {}
        tests = tests.get("and", [tests] if tests else [])
        rows = [
            p
            for p in self.pages.values()
            if p["parent"].get("data_source_id") == data_source_id
            and p["id"] not in self.unshared
            and all(_passes(p, t) for t in tests)
        ]
        order = body["sorts"][0]["timestamp"]
        rows.sort(key=lambda p: (p[order], p["id"]))
        incomplete = bool(self.window_rows) and len(rows) > self.window_rows
        if incomplete:
            rows = rows[: self.window_rows]
        start = int(body.get("start_cursor") or 0)
        answer = self._paged(
            rows, start, body["page_size"], request_status=self._status(incomplete)
        )
        return httpx.Response(200, json=answer)


def _passes(row: dict[str, Any], test: dict[str, Any]) -> bool:
    name = test["timestamp"]
    ((how, stamp),) = test[name].items()
    value, bound = _parsed(row[name]), _parsed(stamp)
    if how == "on_or_after":
        return value >= bound
    if how == "before":
        return value < bound
    if how == "after":
        return value > bound
    raise AssertionError(f"no such test: {how}")


class Workspace(PageStore):
    """The page store, and the registry, sync state and documents a turn reads and writes,
    with each removal record's address and how it was decided."""

    def __init__(self) -> None:
        super().__init__()
        self.sources: list[KnowledgeSource] = []
        self.states: dict[str, dict[str, str]] = {}
        self.docs: dict[str, dict[str, Any]] = {}
        self.audits: list[dict[str, Any]] = []
        self.removals: list[tuple[str, Any]] = []
        self.upserts: list[Any] = []
        # The clock the turns read, later than every revision here: the wall clock's, which
        # the age of the last full reading is judged by (`source_sync.full_due`).
        self.now = datetime.now(UTC).replace(microsecond=0)

    def source(self, items: list[dict[str, Any]] | None = None) -> KnowledgeSource:
        """The workspace source, with `items` beyond its workspace item."""
        src = KnowledgeSource(
            org=ORG,
            namespace=NS,
            name="wiki",
            kind="notion",
            source_id="id-wiki",
            config={},
            items=[{"type": "workspace"}, *(items or [])],
            credential_enc=seal("knowledge_sources.credential", TOKEN),
        )
        self.sources[:] = [src]
        return src

    def detail(self) -> dict[str, Any]:
        return json.loads(self.states["wiki"]["detail"])

    def uri(self, page_id: str) -> str:
        return str(self.pages[page_id]["url"])

    def written(self) -> set[str]:
        """The page ids the source holds a copy of."""
        return {d["metadata"]["ingested_from"] for d in self.docs.values()}

    # -- the registry, state and documents --------------------------------------------

    async def all_active_sources(self) -> list[KnowledgeSource]:
        return [s for s in self.sources if s.active]

    async def pending_delete_sources(self) -> list[KnowledgeSource]:
        return []

    async def inactive_namespaces(self, pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
        return set()

    async def read_states(
        self, org: str, ns: str, names: dict[str, str], **_: Any
    ) -> dict[str, Any]:
        return {n: self.states[n] for n in names if n in self.states}

    async def write_state(
        self, org: str, ns: str, name: str, *, source_id: str, state_value: str, detail: Any
    ) -> None:
        self.states[name] = {"state_value": state_value, "detail": json.dumps(detail)}

    async def get_source(self, org: str, ns: str, name: str) -> KnowledgeSource | None:
        return next((s for s in self.sources if s.name == name and s.active), None)

    async def source_revisions(
        self, org: str, ns: str, tag: str, *, searchable_only: bool = True, pictures: bool = False
    ) -> list[dict[str, str]]:
        """The source's copies in address order, as the store reads them."""
        return [
            {
                "source_uri": uri,
                "file_id": d["metadata"]["ingested_from"],
                "source_revision": d["metadata"]["source_revision"],
                "read_at": d["metadata"].get("read_at", ""),
                "text_sha256": d["metadata"].get("text_sha256", ""),
                "revision": "1",
            }
            for uri, d in sorted(self.docs.items())
            if d["actor"] == SYNC_WORKER_ACTOR and tag in d["tags"]
        ]

    async def every_copy(
        self, org: str, ns: str, tag: str, *, pictures: bool = False
    ) -> list[dict[str, str]]:
        copies = await self.source_revisions(org, ns, tag, searchable_only=False)
        return [{**d, "searchable": "1", "access_json": ""} for d in copies]

    async def mapped_among(
        self, org: str, ns: str, keys: list[tuple[str, int]], **_: Any
    ) -> set[tuple[str, int]]:
        """The keys whose copy was written with its turn map."""
        return {k for k in keys if (d := self.docs.get(k[0])) and d.get("turn_map") is not None}

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Workspace:
        """Route a sync pass's registry, state, document and page store calls here."""
        monkeypatch.setattr(settings, "jwt_secret", "unit-test-root-secret")
        monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 40)
        for name in (
            "all_active_sources",
            "pending_delete_sources",
            "inactive_namespaces",
            "read_states",
            "write_state",
            "get_source",
            "source_revisions",
            "every_copy",
        ):
            monkeypatch.setattr(source_sync.store, name, getattr(self, name))
        monkeypatch.setattr(discussion_turns, "mapped_among", self.mapped_among)

        async def _registry(**kw: Any) -> list[Any]:
            return []

        monkeypatch.setattr(repo_registry, "refresh_db_repos", _registry)
        monkeypatch.setattr(catalog_tags, "trunk_repo_tag", lambda src: "repo:abc")

        @contextlib.asynccontextmanager
        async def _held(name: str, **kw: Any) -> AsyncIterator[bool]:
            yield True

        monkeypatch.setattr(leases, "holding", _held)
        monkeypatch.setattr(leases, "cluster_lease", _held)
        monkeypatch.setattr(source_sync_notion, "_now", lambda: self.now)
        monkeypatch.setattr(source_sync_notion_workspace, "_now", lambda: self.now)
        monkeypatch.setattr(source_sync_notion_unshare, "_now", lambda: self.now)
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))
        monkeypatch.setattr(notion, "get_client", lambda: client)
        monkeypatch.setattr(documents, "get_one", self._get_one)
        monkeypatch.setattr(writes, "handle_knowledge_upsert", self._upsert)
        monkeypatch.setattr(writes, "handle_knowledge_delete", self._delete)
        monkeypatch.setattr(audit, "emit", self._emit)
        monkeypatch.setattr(document_removals, "record_retiring", self._record_retiring)
        return self

    async def _get_one(self, org: str, ns: str, uri: str, **kw: Any) -> Any:
        d = self.docs.get(uri)
        if d is None:
            return None
        return documents.DocumentRow(
            org=org,
            namespace=ns,
            source_uri=uri,
            doc_id="d",
            content="",
            version=1,
            ingested_at="2026-01-01T00:00:00",
            actor=d["actor"],
            tags=d["tags"],
        )

    async def _upsert(self, inp: Any, *, turn_map: Any = None, **_: Any) -> None:
        self.upserts.append(inp)
        self.docs[inp.source_uri] = {
            "actor": pipeline_actor_var.get(),
            "tags": list(inp.tags),
            "metadata": dict(inp.metadata),
            "input": inp,
            "turn_map": turn_map,
        }

    async def _delete(self, inp: Any, **_: Any) -> Any:
        deleted = self.docs.pop(inp.source_uri, None) is not None
        return writes.KnowledgeDeleteOutput(
            deleted=deleted,
            chunks_tombstoned=1,
            outcome="deleted" if deleted else "unchanged",
            revision=0,
            written=deleted,
        )

    async def _emit(self, event: str, **kw: Any) -> str:
        self.audits.append({"event": event, **kw})
        return "h"

    async def _record_retiring(
        self, org: str, ns: str, uris: Any, *, decided: Any, **_: Any
    ) -> list[dict[str, Any]]:
        self.removals.extend((uri, decided) for uri in dict.fromkeys(uris))
        return [{"source_uri": uri} for uri in dict.fromkeys(uris)]


__all__ = [
    "AUTHOR",
    "CREATED",
    "EDITED",
    "NS",
    "ORG",
    "TOKEN",
    "PageStore",
    "Workspace",
    "at_workspace",
    "oid",
    "paragraph",
    "pin_person_listing",
    "under_block",
    "under_page",
]
