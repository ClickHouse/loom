"""A document worker run as a service syncs a source of a shared namespace, against
ClickHouse and a running server: the worker package's loop claims the source with a
service account's token at `POST /v1/{op}`, reads the reader built from the profile
the source was approved on, and uploads what it serves. One test reads a scripted
reader; the other reads a static site on this machine through the sitemap reader.

The tests import the worker package, which is installed beside the server:
`uv pip install --python .venv/bin/python --no-deps -e ./source_worker`."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import threading
from collections.abc import AsyncIterator
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal

import httpx
from loom_source_worker._startup import read_token
from loom_source_worker.loom_client import HttpLoom
from loom_source_worker.readers.sitemap import SitemapSite
from loom_source_worker.service_backend import Profile, ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_main import serve
from loom_source_worker.sync_types import Listed, Page, SourceReader, SyncDocument

from tests.integration._resources import unique_org
from tests.integration.test_source_worker_turn_ch import HOST, _post

SERVICE = "sa:docs-sync"
DOCS = "team-docs"
NAME = "handbook"
QUERY = "quillfen lock dusk bell"
_PAGES = {
    "harbour": "# Harbour rules\n\nThe quillfen lock is closed to barges after the dusk bell.",
    "tides": "# Tide tables\n\nThe marrowgate sluice opens two hours before the spring tide.",
}


class _Site:
    """A reader class: it serves the pages its profile names, whose text the test edits
    between turns. A page's revision is its text's length and first word."""

    def __init__(self, profile: Profile) -> None:
        self.pages: dict[str, str] = dict(profile.config["pages"])

    def reader(self, binding: SyncBinding) -> SourceReader:
        return self

    def _revision(self, page: str) -> str:
        return f"{len(self.pages[page])}-{self.pages[page].split()[1]}"

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        items = [Listed(page, self._revision(page), "", page, "") for page in sorted(self.pages)]
        yield Page(items, [], "end", True)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        return SyncDocument(
            id=document_id,
            title=self.pages[document_id].splitlines()[0].removeprefix("# "),
            text=self.pages[document_id],
            link=f"https://docs.example.test/{document_id}",
            revision=self._revision(document_id),
            modified_at="",
        )

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        return "unknown"


async def _until_idle(loom: HttpLoom, backend: ServiceBackend) -> None:
    """The service's loop, until a claim finds nothing due."""

    async def idle(stop: asyncio.Event, seconds: float) -> None:
        stop.set()

    await serve(
        loom,
        backend,
        readers=backend.readers,
        digests=backend.digests,
        limits=SyncLimits(),
        poll_seconds=60,
        stop=asyncio.Event(),
        wait=idle,
    )


async def test_a_service_workers_documents_reach_a_shared_namespace(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    tmp_path: Path,
) -> None:
    """Fails when the loop does not upload what the reader serves through the HTTP ops,
    when a reader of the shared namespace does not find the copy or is not shown who
    uploaded it, when a second full turn uploads an unchanged page again, or when a
    page the site dropped keeps its copy."""
    base = control_plane_url
    org = worker_source_org(unique_org("service-turn"))
    profile = parse_profile(json.dumps({"reader": "pages", "pages": _PAGES}).encode())
    built: list[_Site] = []

    def pages(held: Profile) -> _Site:
        built.append(_Site(held))
        return built[-1]

    backend = ServiceBackend([profile], {"pages": pages})
    administrator = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
    made = _post(
        base,
        administrator,
        "knowledge.source.worker_assign",
        {
            "org": org,
            "namespace": DOCS,
            "name": NAME,
            "worker_subject": SERVICE,
            "reader": "pages",
            "ref": "docs",
            "generation": 1,
            "profile_digest": profile.digest,
            "selection": "listed",
            "items": [{"id": "site"}],
        },
    )
    assert made.status_code == 200 and made.json()["created"], made.text[:300]
    token = tmp_path / "loom-token"
    token.write_text(mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject=SERVICE))
    token.chmod(0o400)
    loom = HttpLoom(origin=base, org=org, token=partial(read_token, token))
    reader = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")

    def shown() -> dict[str, Any]:
        listed = _post(base, reader, "knowledge.source.list", {"org": org, "namespace": DOCS})
        assert listed.status_code == 200, listed.text[:300]
        (source,) = listed.json()["sources"]
        return dict(source["sync"])

    def hits() -> dict[str, dict[str, Any]]:
        """What a reader of the namespace finds, by the page's id at the site."""
        search = {"org": org, "namespace": DOCS, "query": QUERY, "top_k": 5}
        found = _post(base, reader, "knowledge.search", search)
        assert found.status_code == 200, found.text[:300]
        return {
            hit["synced_from"]["document_id"]: hit
            for hit in found.json()["results"]
            if hit.get("synced_from")
        }

    try:
        await _until_idle(loom, backend)
        sync = shown()
        assert (sync["status"], sync["documents_seen"], sync["changed"]) == ("ok", 2, 2)
        found = hits()
        assert set(found) == {"harbour", "tides"}
        hit = found["harbour"]
        assert hit["source_class"] == "imported"
        assert (hit["title"], hit["source_link"]) == (
            "Harbour rules",
            "https://docs.example.test/harbour",
        )
        assert hit["synced_from"] == {
            "name": NAME,
            "document_id": "harbour",
            "synced_at": sync["verified_at"],
            "uploaded_by": SERVICE,
        }

        # The site edits one page and drops the other; a requested full turn uploads
        # the one and retires the other's copy.
        (site,) = built
        site.pages = {"harbour": _PAGES["harbour"] + "\n\nThe quillfen lock opens at dawn."}
        writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")
        asked = _post(
            base,
            writer,
            "knowledge.source.sync_now",
            {"org": org, "namespace": DOCS, "name": NAME, "full": True},
        )
        assert asked.status_code == 200, asked.text[:300]
        await _until_idle(loom, backend)
        sync = shown()
        assert (sync["status"], sync["documents_seen"]) == ("ok", 1)
        assert (sync["changed"], sync["removed"]) == (1, 1)
        assert set(hits()) == {"harbour"}
    finally:
        await loom.aclose()


ORIGIN = "https://docs.example.com"
# The address the origin's name resolves to in the test: a public one nothing connects to.
_PINNED = ipaddress.IPv6Address("2600::10")
_FIRST = ("quill", "marrow", "tessel", "bramble", "cinder", "dapple")
_SECOND = ("fen", "gate", "wick", "holt", "mere")
# One made-up word a page: what a search for that page asks.
_WORDS = [first + second for first in _FIRST for second in _SECOND]


class _Quiet(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass


class _StaticSite:
    """A site of static files in a directory, served over HTTP on this machine: 30
    pages under `/guide/`, a draft `robots.txt` disallows, and the sitemap that names
    them all."""

    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "guide").mkdir(parents=True)
        (root / "drafts").mkdir()
        self.lastmod = dict.fromkeys(_WORDS, "2026-01-05")
        for word in _WORDS:
            self.write(word, f"The {word} valve is checked before each shift.")
        (root / "drafts" / "plan.html").write_text(self._html("Draft plan", "Not published."))
        (root / "robots.txt").write_text("User-agent: *\nDisallow: /drafts/\n")
        self.publish()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), partial(_Quiet, directory=str(root)))
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @staticmethod
    def _html(title: str, text: str) -> str:
        return (
            f"<!DOCTYPE html><html><head><title>{title}</title></head><body>"
            f"<nav><a href='/'>Every guide</a></nav><main><h1>{title}</h1><p>{text}</p></main>"
            "<footer>Site footer</footer></body></html>"
        )

    def write(self, word: str, text: str) -> None:
        (self.root / "guide" / f"{word}.html").write_text(self._html(f"The {word} guide", text))

    def publish(self) -> None:
        """Write the sitemap of the pages the site has now."""
        urls = [
            f"<url><loc>{ORIGIN}/guide/{word}.html</loc><lastmod>{day}</lastmod></url>"
            for word, day in self.lastmod.items()
        ]
        urls.append(f"<url><loc>{ORIGIN}/drafts/plan.html</loc></url>")
        (self.root / "sitemap.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + "".join(urls)
            + "</urlset>"
        )

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _ToThisMachine(httpx.AsyncBaseTransport):
    """The reader's transport in the test: it carries each request to the static
    site's port. The reader's rules are unchanged: every request it sends is https,
    to the one address its resolver answered, under the origin's name."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._inner = httpx.AsyncHTTPTransport()
        self.paths: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        assert (url.scheme, url.host, url.port) == ("https", str(_PINNED), None)
        assert request.headers["host"] == "docs.example.com"
        assert request.extensions["sni_hostname"] == "docs.example.com"
        self.paths.append(url.raw_path.decode())
        carried = httpx.Request(
            request.method,
            url.copy_with(scheme="http", host="127.0.0.1", port=self._port),
            headers={name: value for name, value in request.headers.items() if name != "host"},
            extensions={"timeout": request.extensions["timeout"]},
        )
        return await self._inner.handle_async_request(carried)

    async def aclose(self) -> None:
        await self._inner.aclose()


async def test_a_static_site_is_imported_edited_and_retired(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    tmp_path: Path,
) -> None:
    """Fails when the sitemap reader does not import each of a site's 30 pages as a
    searchable copy with its title and address, imports a page `robots.txt`
    disallows, requests an unchanged page again, does not upload the one page that
    was edited, or keeps the copy of the one page the site deleted."""
    base = control_plane_url
    org = worker_source_org(unique_org("sitemap-turn"))
    site = _StaticSite(tmp_path / "site")
    carried = _ToThisMachine(site.port)
    waits: list[float] = []

    async def resolve(host: str) -> ipaddress.IPv6Address:
        assert host == "docs.example.com"
        return _PINNED

    async def wait(seconds: float) -> None:
        waits.append(seconds)

    document = {"reader": "sitemap", "origin": ORIGIN, "max_pages": 100, "max_page_bytes": 200_000}
    profile = parse_profile(json.dumps(document).encode())
    backend = ServiceBackend(
        [profile],
        {"sitemap": partial(SitemapSite, transport=carried, resolve=resolve, sleep=wait)},
    )
    administrator = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
    made = _post(
        base,
        administrator,
        "knowledge.source.worker_assign",
        {
            "org": org,
            "namespace": DOCS,
            "name": NAME,
            "worker_subject": SERVICE,
            "reader": "sitemap",
            "ref": "docs",
            "generation": 1,
            "profile_digest": profile.digest,
            "selection": "listed",
            "items": [{"id": ORIGIN}],
        },
    )
    assert made.status_code == 200 and made.json()["created"], made.text[:300]
    token = tmp_path / "loom-token"
    token.write_text(mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject=SERVICE))
    token.chmod(0o400)
    loom = HttpLoom(origin=base, org=org, token=partial(read_token, token))
    reader = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")

    def shown() -> dict[str, Any]:
        listed = _post(base, reader, "knowledge.source.list", {"org": org, "namespace": DOCS})
        assert listed.status_code == 200, listed.text[:300]
        (source,) = listed.json()["sources"]
        return dict(source["sync"])

    def hits(query: str) -> dict[str, dict[str, Any]]:
        """What a reader of the namespace finds for `query`, by the page's path."""
        search = {"org": org, "namespace": DOCS, "query": query, "top_k": 5}
        found = _post(base, reader, "knowledge.search", search)
        assert found.status_code == 200, found.text[:300]
        return {
            hit["synced_from"]["document_id"]: hit
            for hit in found.json()["results"]
            if hit.get("synced_from")
        }

    try:
        await _until_idle(loom, backend)
        sync = shown()
        assert (sync["status"], sync["documents_seen"], sync["changed"]) == ("ok", 30, 30)
        assert sorted(carried.paths) == sorted(
            ["/robots.txt", "/sitemap.xml", *(f"/guide/{word}.html" for word in _WORDS)]
        )
        # Every request after the turn's first waited the profile's delay.
        assert waits == [0.2] * (len(carried.paths) - 1)
        hit = hits("quillfen valve")["/guide/quillfen.html"]
        assert hit["source_class"] == "imported"
        assert (hit["title"], hit["source_link"]) == (
            "The quillfen guide",
            ORIGIN + "/guide/quillfen.html",
        )
        assert hit["synced_from"] == {
            "name": NAME,
            "document_id": "/guide/quillfen.html",
            "synced_at": sync["verified_at"],
            "uploaded_by": SERVICE,
        }
        assert "/guide/cindermere.html" in hits("cindermere valve")

        # The site edits one page and deletes another; a requested full turn reads
        # the one, uploads it and retires the other's copy.
        site.write("quillfen", "The quillfen valve is checked after the thornwick alarm.")
        site.lastmod["quillfen"] = "2026-02-01"
        (site.root / "guide" / "cindermere.html").unlink()
        del site.lastmod["cindermere"]
        site.publish()
        del carried.paths[:]
        writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")
        asked = _post(
            base,
            writer,
            "knowledge.source.sync_now",
            {"org": org, "namespace": DOCS, "name": NAME, "full": True},
        )
        assert asked.status_code == 200, asked.text[:300]
        await _until_idle(loom, backend)
        sync = shown()
        assert (sync["status"], sync["documents_seen"]) == ("ok", 29)
        assert (sync["changed"], sync["removed"]) == (1, 1)
        assert carried.paths == ["/robots.txt", "/sitemap.xml", "/guide/quillfen.html"]
        assert "/guide/quillfen.html" in hits("thornwick alarm")
        assert "/guide/cindermere.html" not in hits("cindermere valve")
    finally:
        await loom.aclose()
        await carried.aclose()
        site.close()
