"""A shared page store source's permission path over the real `knowledge.source.add` in
this process, against the ClickHouse at LOOM_CH_HOST, on a page store fake that answers
the integration's token: an add that names neither `collection_wide_ack` nor `access:
observed` is refused 422 `permission_path_missing` before its probe and stores nothing,
naming the offers its dry run answers. The dry run lists the workspace's top-level pages
and data sources with the pages under each, beside the collection's reader count, and
says the store reports no narrower space; an add with another hash than the dry run's is
refused 409 `preview_changed`, and one with the dry run's is stored collection-wide with
the acknowledgement. Without the kind's verdict on person listing, observed access is
offered nowhere and refused naming the word; with a proven verdict it is offered, named
by the refusal, and an add that sends it is stored observed.

The server runs in this process, which stands in for the kind's committed verdict, the
fleet and mirror readiness, as each case says. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.clients import notion
from server.core import instances
from server.core.ch import get_client, own_write_reads, set_query_tag
from server.identity.app import collection_readers
from server.knowledge.app import conformance
from server.knowledge.domain import native_proof
from server.knowledge.domain.native_proof import NativePersonListing
from server.knowledge.domain.source_contract import PERSON_LISTING
from server.knowledge.store import sources
from tests.integration import _in_process
from tests.integration._delegation import add_grant, add_namespace
from tests.integration._resources import mirrored_sources_on, unique_org
from tests.unit.notion_fake import CREATED, EDITED, TOKEN, PageStore, at_workspace, oid, under_page

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parents[2]
CASES = json.loads((ROOT / "sdk/testdata/refusals/permission_path_missing.json").read_text())[
    "cases"
]
NAME = "wiki"
ADMIN = "ana@example.com"
READERS = (("ben@example.com", "viewer"), ("cy@example.com", "writer"))
HANDBOOK, REQUESTS_DB, REQUESTS = oid(1), oid(2, "2"), oid(3, "3")
COLLECTION_WIDE = {"access": "namespace", "needs_ack": True, "word": ""}
OBSERVED = {"access": "observed", "needs_ack": False, "word": PERSON_LISTING}


def _page_store() -> PageStore:
    """A workspace of two top-level objects: the page Handbook, two pages under it, and
    the data source Requests, three rows in it."""
    store = PageStore()
    store.whole_search = True  # whole objects, titled as the store answers them
    store.add_page(HANDBOOK, title="Handbook")
    for n in (11, 12):
        store.add_page(oid(n), under_page(HANDBOOK))
    store.data_sources[REQUESTS] = {
        "object": "data_source",
        "id": REQUESTS,
        "title": [{"plain_text": "Requests"}],
        "created_time": CREATED,
        "last_edited_time": EDITED,
        "in_trash": False,
        "parent": {"type": "database_id", "database_id": REQUESTS_DB},
        "database_parent": at_workspace(),
    }
    for n in (21, 22, 23):
        store.add_row(oid(n), REQUESTS)
    return store


@dataclass
class Wiki:
    """A restricted collection of one org, its admin's own sign-in session and the page
    store the integration's token reads."""

    http: httpx.AsyncClient
    org: str
    ns: str
    admin: str
    upstream: PageStore

    async def add(self, **body: Any) -> httpx.Response:
        """The admin's add of the workspace source, with `body` over the defaults."""
        sent = {
            "org": self.org,
            "namespace": self.ns,
            "name": NAME,
            "kind": "notion",
            "items": [{"type": "workspace"}],
            "credential": TOKEN,
            **body,
        }
        return await self.http.post(
            "/v1/knowledge.source.add",
            json=sent,
            headers={"Authorization": f"Bearer {self.admin}"},
        )

    async def dry_run(self) -> dict[str, Any]:
        r = await self.add(dry_run=True)
        assert r.status_code == 200, r.text[:400]
        answer: dict[str, Any] = r.json()
        return answer


@pytest_asyncio.fixture
async def wiki(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Callable[..., str]
) -> AsyncIterator[Wiki]:
    set_query_tag("test.notion_paths")

    async def every_replica(_migration: int) -> bool:
        return True  # this process sends no heartbeat, and keeps no earlier answer

    monkeypatch.setattr(instances, "fleet_at_cached", every_replica)
    upstream = _page_store()
    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream.answer))
    monkeypatch.setattr(notion, "get_client", lambda: client)
    org, ns = unique_org("notion-paths"), f"wiki-{uuid.uuid4().hex[:6]}"
    try:
        async with _in_process.served(monkeypatch) as http:
            await add_namespace(get_client(), org, ns, classification="restricted")
            for reader, role in READERS:
                await add_grant(get_client(), org, ns, reader, role)
            admin = mint_test_token(
                org=org,
                namespaces=["*"],
                roles=["org_admin", "admin", "writer"],
                subject=ADMIN,
                is_service_account=False,
                session_id=uuid.uuid4().hex,
                first_party=True,
                ttl_seconds=1800,
            )
            yield Wiki(http, org, ns, admin, upstream)
    finally:
        await client.aclose()


def _verdict(monkeypatch: pytest.MonkeyPatch, listing: NativePersonListing) -> None:
    """The page store's committed live verdict on person listing, as a release that ships
    one: the offers read it from the proof module, the observed add from conformance."""
    held = MappingProxyType({"notion": listing})
    monkeypatch.setattr(native_proof, "NATIVE_PERSON_LISTING", held)
    monkeypatch.setattr(conformance, "NATIVE_PERSON_LISTING", held)


def _detail(r: httpx.Response, status: int) -> dict[str, Any]:
    assert r.status_code == status, r.text[:400]
    detail: dict[str, Any] = r.json()["detail"]
    return detail


async def _stored(w: Wiki) -> Any:
    with own_write_reads():
        return await sources.get_source(w.org, w.ns, NAME)


async def test_a_pathless_add_is_refused_before_its_probe_naming_collection_wide_alone(
    wiki: Wiki,
) -> None:
    w = wiki
    refused = _detail(await w.add(), 422)
    assert (refused["code"], refused["reason"]) == ("VALIDATION_FAILED", "permission_path_missing")
    assert refused["paths"] == [COLLECTION_WIDE] == CASES["observed_unproven"]["paths"]
    assert refused["message"] == CASES["observed_unproven"]["message"]
    assert w.upstream.ledger == []
    assert await _stored(w) is None
    # Observed access is refused for the word the release has not proved.
    observed = _detail(await w.add(access="observed"), 422)
    assert (observed["reason"], observed["word"]) == ("capability_missing", PERSON_LISTING)
    assert (await w.dry_run())["paths"] == [COLLECTION_WIDE]
    assert await _stored(w) is None


async def test_the_dry_run_s_hash_stores_the_acknowledgement_and_another_is_refused(
    wiki: Wiki,
) -> None:
    w = wiki
    readers = (await collection_readers.readers(w.org, w.ns)).count
    shown = await w.dry_run()
    exposure = shown["exposure"]
    assert sorted((r["title"], r["kind"], r["items"]) for r in exposure["roots"]) == [
        ("Handbook", "page", 2),
        ("Requests", "data_source", 3),
    ]
    assert (exposure["counted"], exposure["other"], exposure["complete"]) == (6, 0, True)
    assert (exposure["narrower"], exposure["flagged"]) == ("not_reported", [])
    assert shown["reader_count"] == readers >= len(READERS)
    assert len(shown["ack_hash"]) == 64

    stale = "0" * 64 if shown["ack_hash"] != "0" * 64 else "1" * 64
    assert _detail(await w.add(collection_wide_ack=stale), 409)["reason"] == "preview_changed"
    assert await _stored(w) is None

    added = await w.add(collection_wide_ack=shown["ack_hash"])
    assert added.status_code == 200, added.text[:400]
    held = await _stored(w)
    assert (held.access, held.ack_due_at) == ("namespace", "")
    assert held.collection_wide_ack["reader_count"] == readers
    assert held.collection_wide_ack["preview_sha256"] == shown["ack_hash"]


async def test_a_proven_verdict_offers_observed_and_an_add_sending_it_is_stored_observed(
    wiki: Wiki, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = wiki
    _verdict(monkeypatch, NativePersonListing(True, "", False))
    mirrored_sources_on(monkeypatch)
    assert (await w.dry_run())["paths"] == [COLLECTION_WIDE, OBSERVED]
    refused = _detail(await w.add(), 422)
    assert refused["paths"] == CASES["observed_offered"]["paths"]
    assert refused["message"] == CASES["observed_offered"]["message"]
    assert await _stored(w) is None

    added = await w.add(access="observed")
    assert added.status_code == 200, added.text[:400]
    held = await _stored(w)
    assert (held.access, held.ack_due_at, held.collection_wide_ack) == ("observed", "", {})
