"""Mapped worker turns, against ClickHouse and a running server: the sync engine runs in
process and reads a version 2 HTTP mapping from a scripted origin. A document the
origin fails costs itself and is counted under its reason in the source's
`sync.failed_reasons`, the turn keeps its cursor on that page for the three turns the
server allows, and the other documents reach the namespace. A turn the origin's rate
limit ends retires nothing and leaves the stored checkpoint as it was.

The tests import the worker package, which is installed beside the server:
`uv pip install --python .venv/bin/python --no-deps -e ./source_worker`."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
from functools import partial
from pathlib import Path
from typing import Any

import httpx
from loom_source_worker._startup import read_token
from loom_source_worker.loom_client import HttpLoom
from loom_source_worker.readers.http_mapped import HttpSite
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn

from tests.integration._resources import unique_org
from tests.integration._sources import assign_acknowledged
from tests.integration.test_service_worker_turn import DOCS, NAME, SERVICE
from tests.integration.test_source_worker_turn_ch import HOST, _post

ORIGIN = "https://pages.example.com"
# The address the origin's name resolves to: a public one that no request reaches.
_PIN = ipaddress.IPv6Address("2600::10")
# The pages one listing call of the origin answers.
_PAGE_SIZE = 25
_PAGES = {f"page-{n:03d}": f"# Ledger {n}\n\nEntry {n} of the tally." for n in range(100)}
# The page whose fetch the origin fails, on the listing's second page.
_FAILING = "page-037"
# Uploads enough for one turn to read the hundred pages through.
_WHOLE = SyncLimits(documents_per_turn=200)

# A version 2 mapping of the origin's JSON pages API: a listing by cursor and a fetch.
_MAPPING: dict[str, Any] = {
    "version": 2,
    "link_origins": [ORIGIN],
    "limits": {"max_result_bytes": 200_000, "max_text_bytes": 100_000, "max_pages_per_turn": 8},
    "fetch": {
        "http": {"path": ["v1", "pages", {"$value": "document_id"}]},
        "result": "structured",
        "id_path": "$.id",
        "title_path": "$.title",
        "text_path": "$.body",
        "link_path": "$.url",
        "revision_path": "$.rev",
        "media_type": "text/markdown",
    },
    "list": {
        "http": {"path": ["v1", "pages"], "query": {"token": {"$value": "cursor"}}},
        "result": "structured",
        "items_path": "$.data",
        "id_path": "$.id",
        "revision_path": "$.rev",
        "next_cursor_path": "$.next_token",
        "complete": True,
        "changed_since": False,
    },
    "removed": {"mode": "listing"},
}


class _Origin(httpx.AsyncBaseTransport):
    """The pages API the mapping reads: `pages` by id, listed _PAGE_SIZE a call. A page
    in `refusals` is answered that status and headers in place of its record."""

    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = dict(pages)
        self.refusals: dict[str, tuple[int, dict[str, str]]] = {}

    async def resolve(self, host: str) -> ipaddress.IPv6Address:
        return _PIN

    async def sleep(self, seconds: float) -> None:
        return None

    def _revision(self, page: str) -> str:
        return hashlib.sha256(self.pages[page].encode()).hexdigest()[:12]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/pages":
            ids = sorted(self.pages)
            start = int(request.url.params.get("token") or 0)
            end = start + _PAGE_SIZE
            listed = [{"id": page, "rev": self._revision(page)} for page in ids[start:end]]
            following = str(end) if end < len(ids) else None
            return httpx.Response(200, json={"data": listed, "next_token": following})
        page = path.removeprefix("/v1/pages/")
        if page in self.refusals:
            status, headers = self.refusals[page]
            return httpx.Response(status, json={"message": "no"}, headers=headers)
        record = {
            "id": page,
            "rev": self._revision(page),
            "title": self.pages[page].splitlines()[0].removeprefix("# "),
            "body": self.pages[page],
            "url": f"{ORIGIN}/p/{page}",
        }
        return httpx.Response(200, json=record)


class _Claims(HttpLoom):
    """`HttpLoom` that keeps the checkpoint each of its claims was answered."""

    def __init__(self, **options: Any) -> None:
        super().__init__(**options)
        self.checkpoints: list[str] = []

    async def claim(self, readers: list[str], digests: list[str]) -> dict[str, Any]:
        answer = await super().claim(readers, digests)
        self.checkpoints.append(answer["source"]["checkpoint"])
        return answer


async def test_a_mapped_turn_counts_a_failing_document_and_a_rate_limit_retires_nothing(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    tmp_path: Path,
) -> None:
    """Fails when a document the origin fails with a 504 ends its turn, when the turn
    does not keep its cursor for the three turns the server allows and then move on,
    when the source does not show the reason the document failed, when the other 99
    documents are not stored, or when a turn the origin's 429 ends retires a copy or
    moves the stored checkpoint."""
    base = control_plane_url
    org = worker_source_org(unique_org("mapped-turns"))
    origin = _Origin(_PAGES)
    origin.refusals[_FAILING] = (504, {})
    profile = parse_profile(
        json.dumps({"reader": "http_mapped", "origin": ORIGIN, "mapping": _MAPPING}).encode()
    )
    site = partial(HttpSite, transport=origin, resolve=origin.resolve, sleep=origin.sleep)
    backend = ServiceBackend([profile], {"http_mapped": site})
    registrant = mint_test_token(
        org=org, namespaces=[DOCS], roles=["admin"], subject=HOST, is_service_account=False
    )
    source = {"org": org, "namespace": DOCS, "name": NAME}
    made = assign_acknowledged(
        base,
        registrant,
        {
            **source,
            "worker_subject": SERVICE,
            "upstream_rights": "none",
            "reader": "http_mapped",
            "ref": "pages",
            "generation": 1,
            "profile_digest": profile.digest,
            "selection": "listed",
            "items": [{"id": "site"}],
        },
    )
    assert made.status_code == 200 and made.json()["created"], made.text[:300]
    worker = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject=SERVICE)
    token = tmp_path / "loom-token"
    token.write_text(worker)
    token.chmod(0o400)
    loom = _Claims(origin=base, org=org, token=partial(read_token, token))
    viewer = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")
    writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")

    def shown() -> dict[str, Any]:
        listed = _post(base, viewer, "knowledge.source.list", {"org": org, "namespace": DOCS})
        assert listed.status_code == 200, listed.text[:300]
        (entry,) = listed.json()["sources"]
        return dict(entry["sync"], uri_prefix=entry["uri_prefix"])

    def copies() -> list[str]:
        """The page ids of the source's live copies, as a reader of the namespace lists them."""
        scope = {"org": org, "namespace": DOCS, "uri_prefix": [shown()["uri_prefix"]], "limit": 200}
        listed = _post(base, viewer, "knowledge.list", scope)
        assert listed.status_code == 200, listed.text[:300]
        return sorted(row["source_link"].rsplit("/", 1)[1] for row in listed.json()["rows"])

    def sync_now(**asked: Any) -> None:
        """A request, which starts the next turn at once."""
        answer = _post(base, writer, "knowledge.source.sync_now", {**source, **asked})
        assert answer.status_code == 200, answer.text[:300]

    async def turn() -> TurnReport:
        report = await run_turn(
            loom,
            backend,
            readers=backend.readers,
            digests=backend.digests,
            limits=_WHOLE,
            now=asyncio.get_running_loop().time,
        )
        assert report.outcome == "done", report
        return report

    try:
        # A turn that kept its cursor has the next one wait, unless a request starts it,
        # and a request holds while the listing goes on.
        reports = [await turn()]
        sync_now()
        reports += [await turn() for _ in range(3)]
        failed = {"upstream_unavailable": 1}
        assert [(r.listing, r.error, r.held, r.failed_reasons) for r in reports] == [
            ("partial", "", True, failed),
            ("partial", "", True, failed),
            ("partial", "", True, failed),
            ("complete", "", False, failed),
        ]
        assert [r.counts["uploaded"] for r in reports] == [49, 0, 0, 50]
        stored = [page for page in sorted(_PAGES) if page != _FAILING]
        assert copies() == stored
        sync = shown()
        assert (sync["status"], sync["failed_reasons"]) == ("ok", failed)
        assert sync["unconverted_reasons"] == {"failed": 1}

        # The origin edits a page, whose fetch meets its rate limit: the turn ends there,
        # retires nothing and commits no cursor.
        origin.pages["page-000"] += "\n\nCarried forward."
        origin.refusals = {"page-000": (429, {"Retry-After": "120"})}
        sync_now(full=True)
        limited = await turn()
        assert (limited.error, limited.held, limited.retired) == ("rate_limited", False, 0)
        assert copies() == stored
        sync = shown()
        assert (sync["status"], sync["reason"], sync["removed"]) == ("failed", "rate_limited", 0)
        sync_now()
        claimed = _post(
            base,
            worker,
            "knowledge.source.worker.claim",
            {"org": org, "readers": backend.readers, "profile_digests": backend.digests},
        )
        assert claimed.status_code == 200, claimed.text[:300]
        assert claimed.json()["source"]["checkpoint"] == loom.checkpoints[-1] != ""
    finally:
        await loom.aclose()
        await backend.aclose()
