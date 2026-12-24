"""A worker turn whose upstream fails one document, against ClickHouse and a running
server: the document costs itself and is counted under its reason in the source's
`sync.failed_reasons`, the turn keeps its cursor on the page so that the next turns list
it again, three turns in a row at most, and the other documents reach the namespace. A
turn the upstream's rate limit ends retires nothing.

The tests import the worker package, which is installed beside the server:
`uv pip install --python .venv/bin/python --no-deps -e ./source_worker`."""

from __future__ import annotations

import asyncio
import json
from functools import partial
from pathlib import Path
from typing import Any

from loom_source_worker._startup import read_token
from loom_source_worker.loom_client import HttpLoom
from loom_source_worker.service_backend import Profile, ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from loom_source_worker.sync_types import ReaderCode, ReaderError, SyncDocument

from tests.integration._resources import unique_org
from tests.integration.test_service_worker_turn import DOCS, NAME, SERVICE, _Site
from tests.integration.test_source_worker_turn_ch import HOST, _post

_PAGES = {f"page-{n}": f"# Ledger {n}\n\nEntry {n} of the tally." for n in range(5)}


class _Failing(_Site):
    """`_Site` whose fetch of a page in `fails` raises the code it names."""

    def __init__(self, profile: Profile) -> None:
        super().__init__(profile)
        self.fails: dict[str, ReaderCode] = {}

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        if document_id in self.fails:
            raise ReaderError(self.fails[document_id])
        return await super().fetch(document_id, deadline=deadline)


async def test_a_failing_document_is_counted_with_its_reason_and_holds_the_cursor(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    tmp_path: Path,
) -> None:
    """Fails when a document that times out ends its turn, when the turn does not keep
    its cursor for the three turns the server allows and then move on, when the source
    does not show the reason the document failed, when the other documents are not
    stored, or when a turn the upstream's rate limit ends retires a copy."""
    base = control_plane_url
    org = worker_source_org(unique_org("service-failed"))
    profile = parse_profile(json.dumps({"reader": "pages", "pages": _PAGES}).encode())
    built: list[_Failing] = []

    def reader(held: Profile) -> _Failing:
        built.append(_Failing(held))
        built[-1].fails = {"page-2": "timeout"}
        return built[-1]

    backend = ServiceBackend([profile], {"pages": reader})
    registrant = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
    source = {"org": org, "namespace": DOCS, "name": NAME}
    made = _post(
        base,
        registrant,
        "knowledge.source.worker_assign",
        {
            **source,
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
    viewer = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")
    writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")

    def shown() -> dict[str, Any]:
        listed = _post(base, viewer, "knowledge.source.list", {"org": org, "namespace": DOCS})
        assert listed.status_code == 200, listed.text[:300]
        (entry,) = listed.json()["sources"]
        return dict(entry["sync"], uri_prefix=entry["uri_prefix"])

    def copies() -> list[str]:
        """The page ids of the source's live copies, as a reader of the namespace lists them."""
        scope = {"org": org, "namespace": DOCS, "uri_prefix": [shown()["uri_prefix"]], "limit": 50}
        listed = _post(base, viewer, "knowledge.list", scope)
        assert listed.status_code == 200, listed.text[:300]
        return sorted(row["source_link"].rsplit("/", 1)[1] for row in listed.json()["rows"])

    async def turn() -> TurnReport:
        report = await run_turn(
            loom,
            backend,
            readers=backend.readers,
            digests=backend.digests,
            limits=SyncLimits(),
            now=asyncio.get_running_loop().time,
        )
        assert report.outcome == "done", report
        return report

    try:
        reports = [await turn() for _ in range(4)]
        timed_out = {"timeout": 1}
        assert [(r.listing, r.error, r.held, r.failed_reasons) for r in reports] == [
            ("partial", "", True, timed_out),
            ("partial", "", True, timed_out),
            ("partial", "", True, timed_out),
            ("complete", "", False, timed_out),
        ]
        assert reports[0].counts["uploaded"] == 4
        stored = [page for page in sorted(_PAGES) if page != "page-2"]
        assert copies() == stored
        sync = shown()
        assert (sync["status"], sync["failed_reasons"]) == ("ok", timed_out)
        assert sync["unconverted_reasons"] == {"failed": 1}

        # The site drops a page and edits another, whose fetch meets the upstream's rate
        # limit: the turn ends there and retires nothing.
        (site,) = built
        site.pages = {page: text for page, text in _PAGES.items() if page != "page-4"}
        site.pages["page-0"] += "\n\nCarried forward."
        site.fails = {"page-0": "rate_limited"}
        asked = _post(base, writer, "knowledge.source.sync_now", {**source, "full": True})
        assert asked.status_code == 200, asked.text[:300]
        limited = await turn()
        assert (limited.error, limited.held, limited.retired) == ("rate_limited", False, 0)
        assert copies() == stored
        sync = shown()
        assert (sync["status"], sync["reason"], sync["removed"]) == ("failed", "rate_limited", 0)
    finally:
        await loom.aclose()
