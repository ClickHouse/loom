"""An upstream held as a model, for the tests that drive the reference readers through
the changes an upstream makes: its documents in listing order, its clock, and an adapter
for each reader's protocol that answers from the model as it is at each request.

- `mapped_caller` serves the tools of `fixtures/mapped/example/mapping.json`.
- `sitemap_origin` serves a sitemap index of files of three pages each, and the pages.
- `table_origin` is the scripted ClickHouse of `table_fakes`, its rows the model's, a
  deleted document a row marked deleted.
- `mcp_app` serves the mapped tools over the protocol's Streamable HTTP transport.

`ModelBackend` binds a sync turn's reader to the model through one adapter, behind the
turn's faults, and `turn` runs one turn of it against a Loom held in memory.

The model's clock is the readers' clock; the upstream stamps a write by its own, which
is `skew` off it. A document's modified time never moves back when it is edited.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import math
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar, Literal

import httpx
import site_fakes
import table_fakes
from loom_source_worker import sync
from loom_source_worker.conformance.fake_loom import MemoryLoom
from loom_source_worker.conformance.fake_upstream import (
    NO_FAULTS,
    Faults,
    FaultyCaller,
    FaultyTransport,
    during,
)
from loom_source_worker.conformance.harness import Subject
from loom_source_worker.mapping import Mapping, load
from loom_source_worker.readers.mcp_mapped import mcp_reader
from loom_source_worker.readers.sitemap import SitemapSite
from loom_source_worker.readers.table import TableSource
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import (
    Page,
    ReaderError,
    SourceReader,
    SyncDocument,
    ToolDefinition,
    ToolResult,
)
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

EXAMPLE = Path(__file__).parent / "fixtures" / "mapped" / "example"
START = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)
SCOPE = "scope-0001"  # the collection the example mapping lists
PAGE_SIZE = 2  # the example mapping's `page_size`
SITEMAP_FILE_PAGES = 3  # the pages one sitemap file names
_TOOLS: list[dict[str, Any]] = json.loads((EXAMPLE / "tools.json").read_text())
_MS = timedelta(milliseconds=1)


def mapping() -> Mapping:
    return load((EXAMPLE / "mapping.json").read_bytes())


@dataclass
class Doc:
    title: str
    text: str
    modified: datetime  # as the upstream's clock stamped the last write


@dataclass
class ModelUpstream:
    docs: dict[str, Doc] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)  # the listing order of `docs`
    # Each deleted document and when the upstream stamped its deletion.
    deleted: dict[str, datetime] = field(default_factory=dict)
    now: datetime = START
    skew: timedelta = timedelta(0)
    created: int = 0

    def _stamp(self, after: datetime | None = None) -> datetime:
        """The upstream's time of a write now, past `after`, the document's last write."""
        self.now += timedelta(seconds=1)
        stamp = self.now + self.skew
        return stamp if after is None else max(stamp, after + _MS)

    def create(self, text: str) -> str:
        self.created += 1
        document_id = f"doc-{self.created:04d}"
        self.docs[document_id] = Doc(f"Page {self.created}", text, self._stamp())
        self.order.append(document_id)
        return document_id

    def edit(self, document_id: str, text: str) -> None:
        doc = self.docs[document_id]
        doc.text, doc.modified = text, self._stamp(doc.modified)

    def delete(self, document_id: str) -> None:
        doc = self.docs.pop(document_id)
        self.order.remove(document_id)
        self.deleted[document_id] = self._stamp(doc.modified)

    def reorder(self) -> None:
        self.order = self.order[1:] + self.order[:1]


def _written(when: datetime) -> str:
    """A time as the example upstream writes `last_edited_time`."""
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{when.microsecond // 1000:03d}Z"


class MappedCaller:
    """The example mapping's tools over the model: `query-collection` lists the
    documents modified at or after `edited_on_or_after`, `PAGE_SIZE` a page, each next
    cursor naming the last document listed; `fetch-page` answers a page's text, or
    `Not found:` for a deleted one."""

    def __init__(self, model: ModelUpstream) -> None:
        self._model = model

    async def list_tools(self, *, deadline: float) -> list[ToolDefinition]:
        return [
            ToolDefinition(tool["name"], tool["inputSchema"], tool.get("outputSchema"), True)
            for tool in _TOOLS
        ]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        if name == "fetch-page":
            return self._page(arguments["id"])
        assert name == "query-collection", name
        query = arguments["data"]
        assert query["collection_id"] == SCOPE and query["page_size"] == PAGE_SIZE
        since = query.get("edited_on_or_after")
        model = self._model
        ids = [
            one
            for one in model.order
            if since is None or model.docs[one].modified >= datetime.fromisoformat(since)
        ]
        after = query.get("start_cursor")
        start = ids.index(after) + 1 if after in ids else 0
        listed = ids[start : start + PAGE_SIZE]
        more = start + PAGE_SIZE < len(ids)
        body = {
            "results": [
                {
                    "id": one,
                    "title": model.docs[one].title,
                    "url": f"https://docs.example.test/{one}",
                    "last_edited_time": _written(model.docs[one].modified),
                }
                for one in listed
            ],
            "has_more": more,
            "next_cursor": listed[-1] if more else None,
        }
        return ToolResult(None, [json.dumps(body)], False)

    def _page(self, document_id: str) -> ToolResult:
        doc = self._model.docs.get(document_id)
        if doc is None:
            return ToolResult(None, [f"Not found: no page has the id {document_id}."], True)
        page = (
            f'<page id="{document_id}">\n<title>{doc.title}</title>\n'
            f"<content>\n{doc.text}\n</content>\n</page>"
        )
        return ToolResult(None, [page], False)


def mapped_revision(model: ModelUpstream, document_id: str) -> str:
    """The revision the mapped reader reads for a document: its listed edit time."""
    return _written(model.docs[document_id].modified)


class SitemapOrigin(httpx.AsyncBaseTransport):
    """The model as a documentation site: `/sitemap.xml` is an index of files naming
    SITEMAP_FILE_PAGES pages each, in listing order, every page with its `<lastmod>`,
    and `/docs/<id>` the page; no `robots.txt`."""

    def __init__(self, model: ModelUpstream) -> None:
        self._model = model

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path, model = request.url.path, self._model
        files = max(1, math.ceil(len(model.order) / SITEMAP_FILE_PAGES))
        xml = {"content-type": "application/xml"}
        if path == "/sitemap.xml":
            content = site_fakes.index(*(f"/sitemap-{n}.xml" for n in range(files)))
            return httpx.Response(200, content=content, headers=xml)
        if path.startswith("/sitemap-"):
            n = int(path.removeprefix("/sitemap-").removesuffix(".xml"))
            named = model.order[n * SITEMAP_FILE_PAGES : (n + 1) * SITEMAP_FILE_PAGES]
            entries = [(f"/docs/{one}", sitemap_revision(model, one)) for one in named]
            return httpx.Response(200, content=site_fakes.urlset(*entries), headers=xml)
        doc = model.docs.get(path.removeprefix("/docs/"))
        if doc is None:
            return httpx.Response(404, text="not found")
        html = {"content-type": "text/html; charset=utf-8"}
        return httpx.Response(200, content=site_fakes.page(doc.title, doc.text), headers=html)


def sitemap_revision(model: ModelUpstream, document_id: str) -> str:
    """The revision the sitemap reader reads for a page: its `<lastmod>`."""
    return model.docs[document_id].modified.isoformat()


class TableOrigin(table_fakes.Table):
    """The scripted ClickHouse of `table_fakes` holding the model's rows at each
    request: a document's row at its modified time, a deleted one marked deleted at
    its deletion."""

    def __init__(self, model: ModelUpstream) -> None:
        super().__init__()
        self._model = model

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        model = self._model
        self.rows = [
            *(
                table_fakes.Row(one, _ms(doc.modified), body=doc.text, title=doc.title)
                for one, doc in model.docs.items()
            ),
            *(table_fakes.Row(one, _ms(at), deleted=1) for one, at in model.deleted.items()),
        ]
        return await super().handle_async_request(request)


def _ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def table_revision(model: ModelUpstream, document_id: str) -> str:
    """The revision the table reader reads for a row: its time, in milliseconds."""
    return str(_ms(model.docs[document_id].modified))


async def _public(host: str) -> ipaddress.IPv6Address:
    return ipaddress.IPv6Address("2600::30")


async def _no_wait(seconds: float) -> None:
    """A model answers at once: no delay between requests."""


def _mapped(model: ModelUpstream, caller: Any, scratch: Path) -> SourceReader:
    return mcp_reader(mapping(), caller, items=[], scope=SCOPE, now=lambda: model.now)


def _sitemap(model: ModelUpstream, transport: Any, scratch: Path) -> SourceReader:
    profile = site_fakes.profile(sitemap_path="/sitemap.xml")
    site = SitemapSite(profile, transport=transport, resolve=_public, sleep=_no_wait)
    return site.reader(site_fakes.BINDING)


def _table(model: ModelUpstream, transport: Any, scratch: Path) -> SourceReader:
    password = scratch / "password"
    if not password.exists():
        table_fakes.secret(password, "table-password")
    profile = table_fakes.profile(password, "deleted", page_rows=PAGE_SIZE)
    return TableSource(profile, transport=transport, resolve=_public).reader(table_fakes.BINDING)


@dataclass(frozen=True)
class Adapter:
    """One reference reader over the model. `origin` answers the reader's protocol
    from the model: a tool caller or an HTTP transport. `reader(model, origin,
    scratch)` builds a turn's reader whose requests go to `origin`, which may hold the
    turn's faults in front of the model's; `scratch` is a directory the caller owns.
    `revision` is the revision the reader reads for a document, and the reader's id of
    a document is `prefix` and its model id."""

    origin: Callable[[ModelUpstream], Any]
    reader: Callable[[ModelUpstream, Any, Path], SourceReader]
    revision: Callable[[ModelUpstream, str], str]
    prefix: str = ""


ADAPTERS: dict[str, Adapter] = {
    "mapped": Adapter(MappedCaller, _mapped, mapped_revision),
    "sitemap": Adapter(SitemapOrigin, _sitemap, sitemap_revision, "/docs/"),
    "table": Adapter(TableOrigin, _table, table_revision),
}


class Stepped:
    """`inner`, each call made in the class of step it is: a listing's page, a fetch or
    a removal lookup, so a fault set for one class fails only calls of it. `pages` are
    the pages it listed and `unfetched` the ids whose fetch raised. It is paced by no
    upstream budget."""

    budgeted: ClassVar[bool] = False

    def __init__(self, inner: SourceReader) -> None:
        self._inner = inner
        self.absence_retires = inner.absence_retires
        self.pages: list[Page] = []
        self.unfetched: set[str] = set()

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        pages = self._inner.list_since(checkpoint, full=full, deadline=deadline)
        try:
            while True:
                with during("listing"):
                    try:
                        page = await anext(pages)
                    except StopAsyncIteration:
                        return
                self.pages.append(page)
                yield page
        finally:
            close = getattr(pages, "aclose", None)
            if close is not None:
                await close()

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        with during("fetch"):
            try:
                return await self._inner.fetch(document_id, deadline=deadline)
            except ReaderError:
                self.unfetched.add(document_id)
                raise

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        with during("lookup"):
            return await self._inner.removed(document_id, deadline=deadline)


@dataclass
class ModelBackend:
    """`SyncBackend` whose every binding reads the model through `adapter`, behind the
    turn's `faults`. `reader` is the last reader bound."""

    model: ModelUpstream
    adapter: Adapter
    scratch: Path
    faults: Faults = NO_FAULTS
    reader: Stepped | None = None

    def __post_init__(self) -> None:
        self._origin = self.adapter.origin(self.model)

    async def bind(self, binding: SyncBinding) -> SourceReader:
        faulty: FaultyTransport | FaultyCaller
        if isinstance(self._origin, httpx.AsyncBaseTransport):
            faulty = FaultyTransport(self._origin, self.faults)
        else:
            faulty = FaultyCaller(self._origin, self.faults)
        self.reader = Stepped(self.adapter.reader(self.model, faulty, self.scratch))
        return self.reader

    async def still_bound(self, binding: SyncBinding) -> bool:
        return True

    def qualification_plan(self, binding: SyncBinding) -> Subject | None:
        return None

    def declared_contract(self, binding: SyncBinding) -> None:
        return None

    def link_pattern(self, binding: SyncBinding) -> str:
        return ""


async def turn(loom: MemoryLoom, backend: ModelBackend) -> sync.TurnReport:
    """One sync turn of the model's source against `loom`, every put it lists allowed,
    with no wait for any upstream budget."""
    loop = asyncio.get_running_loop()
    return await sync.run_turn(
        loom,
        backend,
        readers=["model"],
        digests=["a" * 64],
        limits=sync.SyncLimits(documents_per_turn=1000),
        now=loop.time,
        sleep=_no_wait,
    )


class _Endpoint:
    """The session manager as the ASGI app of one route."""

    def __init__(self, manager: StreamableHTTPSessionManager) -> None:
        self._manager = manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._manager.handle_request(scope, receive, send)


def mcp_app(model: ModelUpstream, called: list[str] | None = None) -> Starlette:
    """The model's mapped tools served over Streamable HTTP at `/mcp`, with a session:
    `tools/list` and `tools/call`, nothing else; `called` collects the name of each tool
    called. The app runs the session manager for its lifespan."""
    server: Server[Any, Any] = Server("model-upstream")
    caller = MappedCaller(model)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=tool["name"],
                description=tool.get("description"),
                inputSchema=tool["inputSchema"],
                annotations=types.ToolAnnotations(readOnlyHint=True),
            )
            for tool in _TOOLS
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        if called is not None:
            called.append(name)
        if name not in {tool["name"] for tool in _TOOLS}:
            raise ValueError(f"no tool named {name}")
        result = await caller.call_tool(name, arguments, deadline=math.inf)
        content = [types.TextContent(type="text", text=text) for text in result.texts]
        return types.CallToolResult(content=content, isError=result.is_error)

    manager = StreamableHTTPSessionManager(app=server, stateless=False)

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with manager.run():
            yield

    route = Route("/mcp", _Endpoint(manager), methods=["GET", "POST", "DELETE"])
    return Starlette(routes=[route], lifespan=lifespan)
