"""A document worker run as a service syncs a source of a shared namespace, against
ClickHouse and a running server: the worker package's loop claims the source with a
service account's token at `POST /v1/{op}`, reads a scripted reader built from the
profile the source was approved on, and uploads what it serves.

The test imports the worker package, which is installed beside the server:
`uv pip install --python .venv/bin/python --no-deps -e ./source_worker`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from functools import partial
from pathlib import Path
from typing import Any, Literal

from loom_source_worker._startup import read_token
from loom_source_worker.loom_client import HttpLoom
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
        assert hit["synced_from"] == {
            "name": NAME,
            "title": "Harbour rules",
            "link": "https://docs.example.test/harbour",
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
