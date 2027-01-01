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
by the refusal, and an add that sends it is stored observed. Its listing pass then lists
each presenter's pages through their own token on the fake and stores each page once,
read by the set of the presenters that list it, and no read of a reader who presents
nothing, nor of a presenter who does not list a page, names that page's copy.

The server runs in this process, which stands in for the kind's committed verdict, the
fleet, mirror readiness, the presenters' standing and their connected accounts, as each
case says. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.clients import notion
from server.clients._checked_access import CheckedAccess
from server.core import instances
from server.core.ch import get_client, own_write_reads, sequential_reads, set_query_tag
from server.identity.app import collection_readers
from server.knowledge.app import connected_accounts, source_sync, source_sync_notion_unshare
from server.knowledge.app import presenters as presenting
from server.knowledge.domain import access_list, observed
from server.knowledge.domain.native_proof import NativePersonListing
from server.knowledge.domain.source_contract import PERSON_LISTING
from server.knowledge.domain.sources import KnowledgeSource, source_id_tag, stored_uri
from server.knowledge.store import presenters, sources
from tests.integration import _in_process
from tests.integration._delegation import add_grant, add_namespace
from tests.integration._resources import mirrored_sources_on, past_rate_limit, unique_org
from tests.integration.fixtures.access import _unsent
from tests.unit.connected_account_fake import checked
from tests.unit.notion_fake import (
    CREATED,
    EDITED,
    TOKEN,
    PageStore,
    at_workspace,
    oid,
    paragraph,
    pin_person_listing,
    under_page,
)

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parents[2]
CASES = json.loads((ROOT / "sdk/testdata/refusals/permission_path_missing.json").read_text())[
    "cases"
]
NAME = "wiki"
ADMIN = "ana@example.com"
READERS = (("ben@example.com", "viewer"), ("cy@example.com", "writer"))
HANDBOOK, REQUESTS_DB, REQUESTS = oid(1), oid(2, "2"), oid(3, "3")
# The two pages under Handbook, and the word only each one's text holds.
P, Q = oid(11), oid(12)
WORDS = {P: "quillfeather", Q: "marrowlight"}
COLLECTION_WIDE = {"access": "namespace", "needs_ack": True, "word": ""}
OBSERVED = {"access": "observed", "needs_ack": False, "word": PERSON_LISTING}
# Two people who present the observed source, each their own account's token: xena
# opens P and Q and stores the pages only she opens, zane opens Q.
XENA, ZANE = "xena@example.com", "zane@example.com"
OWN_TOKENS = {XENA: "ntn_own_token_of_xena", ZANE: "ntn_own_token_of_zane"}
OPENS = {XENA: (P, Q), ZANE: (Q,)}
# A reader of the collection who presents nothing.
BEN = READERS[0][0]


def _link(page_id: str) -> str:
    """A page's link as the store gives it: its title, then its id without dashes."""
    return f"https://www.notion.so/Notes-{page_id.replace('-', '')}"


def _page_store() -> PageStore:
    """A workspace of two top-level objects: the page Handbook, the pages P and Q under
    it, and the data source Requests, three rows in it."""
    store = PageStore()
    store.whole_search = True  # whole objects, titled as the store answers them
    store.add_page(HANDBOOK, title="Handbook")
    for page_id, word in WORDS.items():
        store.add_page(page_id, under_page(HANDBOOK), url=_link(page_id))
        store.blocks[page_id] = [paragraph(f"The {word} beacon marks the reef.")]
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
        store.add_row(oid(n), REQUESTS, url=_link(oid(n)))
        store.blocks[oid(n)] = [paragraph(f"Request number {n}.")]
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
    mint: Callable[..., str]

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

    async def read(self, person: str, op: str, body: dict[str, Any]) -> httpx.Response:
        """`op` on the collection as `person`'s own sign-in session."""
        token = self.mint(
            org=self.org,
            namespaces=[self.ns],
            roles=["viewer"],
            subject=person,
            is_service_account=False,
            first_party=True,
            session_id=uuid.uuid4().hex,
            ttl_seconds=1800,
        )
        return await past_rate_limit(
            lambda: self.http.post(
                f"/v1/{op}",
                json={"org": self.org, "namespace": self.ns, **body},
                headers={"Authorization": f"Bearer {token}"},
            )
        )


@pytest_asyncio.fixture
async def wiki(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Callable[..., str]
) -> AsyncIterator[Wiki]:
    set_query_tag("test.notion_paths")

    async def every_replica(_migration: int) -> bool | None:
        return True  # this process sends no heartbeat, and keeps no earlier answer

    monkeypatch.setattr(instances, "fleet_state_cached", every_replica)
    upstream = _page_store()
    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream.answer))
    monkeypatch.setattr(notion, "get_client", lambda: client)
    org, ns = unique_org("notion-paths"), f"wiki-{uuid.uuid4().hex[:6]}"
    try:
        async with _in_process.served(monkeypatch) as http:
            await add_namespace(get_client(), org, ns, classification="restricted")
            # A restricted namespace requires a grant even for the org admin running the preview.
            await add_grant(get_client(), org, ns, ADMIN, "admin")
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
            yield Wiki(http, org, ns, admin, upstream, mint_test_token)
    finally:
        await client.aclose()


def _detail(r: httpx.Response, status: int) -> dict[str, Any]:
    assert r.status_code == status, r.text[:400]
    detail: dict[str, Any] = r.json()["detail"]
    return detail


async def _stored(w: Wiki) -> Any:
    with own_write_reads():
        return await sources.get_source(w.org, w.ns, NAME)


async def test_a_pathless_add_is_refused_before_its_probe_naming_collection_wide_alone(
    wiki: Wiki, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = wiki
    pin_person_listing(monkeypatch, None)
    refused = _detail(await w.add(), 422)
    assert (refused["code"], refused["reason"]) == ("VALIDATION_FAILED", "permission_path_missing")
    assert refused["paths"] == [COLLECTION_WIDE] == CASES["observed_unproven"]["paths"]
    assert refused["message"] == CASES["observed_unproven"]["message"]
    assert w.upstream.ledger == []
    assert await _stored(w) is None
    # Observed access is refused for the word the release has not proved.
    unproven = _detail(await w.add(access="observed"), 422)
    assert (unproven["reason"], unproven["word"]) == ("capability_missing", PERSON_LISTING)
    unsupported = await w.add(access="mirrored")
    assert unsupported.status_code == 422, unsupported.text[:400]
    assert (await w.dry_run())["paths"] == [COLLECTION_WIDE]
    assert await _stored(w) is None


async def _turn(src: KnowledgeSource, *, partial: bool = False) -> source_sync.TurnResult:
    run = source_sync.Pass(budget=source_sync._budget(), left=2 if partial else 40)
    ended = await source_sync._sync_one(src, run, source_sync.PassResult())
    assert ended is not None
    if partial:
        assert ended.cut, ended
    else:
        assert ended.status == "ok" and not ended.cut, ended
    return ended


async def test_an_excluded_database_keeps_its_rows_out_of_the_collection(wiki: Wiki) -> None:
    items = [{"type": "workspace"}, {"type": "exclude_data_source", "id": REQUESTS}]
    preview = await wiki.add(items=items, dry_run=True)
    assert preview.status_code == 200, preview.text[:400]
    added = await wiki.add(items=items, collection_wide_ack=preview.json()["ack_hash"])
    assert added.status_code == 200, added.text[:400]
    await _turn(await _stored(wiki))
    listed = await wiki.read(BEN, "knowledge.list", {})
    assert listed.status_code == 200, listed.text[:400]
    uris = {row["source_uri"] for row in listed.json()["rows"]}
    assert {_link(P), _link(Q)} <= uris
    assert not uris.intersection(_link(oid(n)) for n in (21, 22, 23))


async def test_a_reader_sees_the_acknowledged_workspace_until_a_page_is_unshared(
    wiki: Wiki,
    monkeypatch: pytest.MonkeyPatch,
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

    stale = "0" * 64
    assert _detail(await w.add(collection_wide_ack=stale), 409)["reason"] == "preview_changed"
    assert await _stored(w) is None

    added = await w.add(collection_wide_ack=shown["ack_hash"])
    assert added.status_code == 200, added.text[:400]
    held = await _stored(w)
    assert (held.access, held.ack_due_at) == ("namespace", "")
    assert held.collection_wide_ack["reader_count"] == readers
    assert held.collection_wide_ack["preview_sha256"] == shown["ack_hash"]

    await _turn(held, partial=True)
    await _turn(held)
    pages = {**WORDS, **{oid(n): f"Request number {n}" for n in (21, 22, 23)}}
    for page, text in pages.items():
        read = await w.read(BEN, "knowledge.get", {"source_uri": stored_uri(held, _link(page))})
        assert read.status_code == 200 and text in read.json()["content"], read.text[:400]

    # Both pages disappear from search. Only a direct lookup can tell which was unshared.
    w.upstream.unshared.add(P)
    w.upstream.unlisted.add(Q)
    later = datetime.now(UTC) + timedelta(hours=4)
    monkeypatch.setattr(source_sync_notion_unshare, "_now", lambda: later)
    await _turn(held)
    gone = await w.read(BEN, "knowledge.get", {"source_uri": _link(P)})
    kept = await w.read(BEN, "knowledge.get", {"source_uri": _link(Q)})
    assert gone.status_code == 200 and gone.json()["found"] is False
    assert kept.status_code == 200 and WORDS[Q] in kept.json()["content"]


async def test_a_proven_verdict_offers_observed_and_its_pass_stores_copies_no_other_reader_reads(
    wiki: Wiki, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = wiki
    pin_person_listing(monkeypatch, NativePersonListing(True, "", False))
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

    copies = await _listed_by_presenters(w, held, monkeypatch)
    uri = {page: stored_uri(held, _link(page)) for page in WORDS}
    assert copies == {uri[P]: _set_of(XENA), uri[Q]: _set_of(XENA, ZANE)}
    accessible = await w.read(ZANE, "knowledge.get", {"source_uri": _link(Q)})
    assert accessible.status_code == 200 and WORDS[Q] in accessible.json()["content"], (
        accessible.text[:400]
    )
    await _reads_none(w, ZANE, [P])
    await _reads_none(w, BEN, [P, Q])


def _set_of(*people: str) -> access_list.AccessList:
    return access_list.AccessList(presenters=observed.presenter_set_id(people))


async def _listed_by_presenters(
    w: Wiki, src: KnowledgeSource, monkeypatch: pytest.MonkeyPatch
) -> dict[str, access_list.AccessList]:
    """XENA and ZANE, each still a reader of the collection, present `src` through their
    own accounts, and one listing pass of it runs as its sync turn does, through the page
    store's listing functions on the fake. Each stored copy's list, by address."""

    async def still(src: KnowledgeSource, row: presenters.PresenterRow) -> bool:
        return True

    async def account(src: KnowledgeSource, person: str, *_: Any, **__: Any) -> CheckedAccess:
        return checked("notion", OWN_TOKENS[person])

    monkeypatch.setattr(presenting, "still_presents", still)
    monkeypatch.setattr(connected_accounts, "presenter_access", account)
    for person, pages in OPENS.items():
        await add_grant(get_client(), w.org, w.ns, person, "viewer")
        for page_id in pages:
            w.upstream.share(page_id, OWN_TOKENS[person])
    await presenters.write(
        [
            presenters.presenter_row(
                w.org,
                w.ns,
                src.source_id,
                person,
                connection_id=f"conn-{person.split('@')[0]}",
                consented_at=datetime.now(UTC),
                notice_version=observed.NOTICE_VERSION,
                version=1,
                # Xena's alone: P, which only she opens, is stored only with her opt-in.
                single_presenter_opt_in=person == XENA,
            )
            for person in OPENS
        ]
    )
    ended = await _turn(src)
    with sequential_reads():
        found = await sources.every_copy(w.org, ended.mirror, source_id_tag(src.source_id))
    return {c["source_uri"]: access_list.from_json(c["access_json"]) for c in found}


def _reads(uris: Sequence[str]) -> list[tuple[str, dict[str, Any]]]:
    """Every read that could show the copies at `uris`, sent with no word only their text
    holds: search with its coverage, grep, the listing, a fetch of each, an answer, and
    the counts and the cards of the collection's sources."""
    query = "beacon reef"
    return [
        ("knowledge.search", {"query": query, "coverage": "full"}),
        ("search.query", {"query": query}),
        ("knowledge.grep", {"pattern": "beacon"}),
        ("knowledge.list", {}),
        *(("knowledge.get", {"source_uri": uri}) for uri in uris),
        ("memory.ask", {"query": query}),
        ("knowledge.inspect", {}),
        ("knowledge.catalog", {}),
    ]


async def _reads_none(w: Wiki, person: str, pages: Sequence[str]) -> None:
    """Fails when a read of `person` names the word or the copy's address of any of
    `pages` in any value but an echo of one the call sent."""
    # Readers address a mirrored copy by its public link.
    uris = [_link(page) for page in pages]
    hidden = [*uris, *(WORDS[page] for page in pages)]
    for op, body in _reads(uris):
        seen = await w.read(person, op, body)
        assert seen.status_code != 500, (person, op, seen.text[:300])
        leaked = [h for h in hidden if h in _unsent(seen, body.values())]
        assert not leaked, (person, op, leaked, seen.text[:400])
