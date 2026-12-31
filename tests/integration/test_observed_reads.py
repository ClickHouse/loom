"""An observed source's copies through the real routes in this process, against the
ClickHouse at LOOM_CH_HOST. Of two copies, P named by the presenter set of ada alone and
Q by the set of ada and zoe, both presenting with a fresh complete listing: ada finds,
lists and reads P and Q, zoe Q alone, and bob, who reads the collection and does not
present, neither, on `knowledge.search`, `search.query`, `knowledge.list` and
`knowledge.get`. A presenter whose last complete listing aged past the bound, who stopped
or who never completed one reads nothing, and neither does a service token. A
presenter's `not_linked` search leaves out the copy a visible link reaches. A person who
could present and does not, in a primary sign-in session or on a token that reads as its
creator, is told in the coverage block to connect and present, by the source's name, its
collection and where to connect, never by an item of it; a service token, a caller who
does not read the collection and an operator of another org who reads it through a
platform grant are told nothing. A bot's own token, a delegated and an acting-for call are
the delegation suite's (`test_delegation_tokens.py`).

Inspect's presenter counts of the source equal its presenter rows, and the source list
and inspect state one rule of who reads for one source of each path.

The server here runs in this process, which turns mirrored sources on and keeps mirror
readiness green. The copies, their presenter sets and the presenter rows are written as a
listing pass leaves them (`_observed_copy`). Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth.jwt import mint_token
from server.core.ch import set_query_tag
from server.knowledge.app import connections
from server.knowledge.domain import observed
from server.knowledge.domain import sources as domain
from server.knowledge.store import presenters as presenter_store
from server.settings import settings
from tests.integration import _in_process, _observed_copy
from tests.integration._delegation import add_grant, add_namespace, stored_now
from tests.integration._observed_copy import KIND, NAME, TITLE, ObservedCopy
from tests.integration._resources import grant_rows, mirrored_sources_on, unique_org

pytestmark = pytest.mark.asyncio

# The paths a reader finds, lists or reads a copy by.
PATHS = ("knowledge.search", "search.query", "knowledge.list", "knowledge.get")


@dataclass
class World:
    """An org whose collection holds an observed source with two copies: `p`, named by
    the presenter set of ada alone, and `q`, by the set of ada and zoe. ada, zoe and bob
    read the collection, and ada and zoe present with a fresh complete listing; carol
    reads another collection, `other`, alone."""

    client: httpx.AsyncClient
    mint: Callable[..., str]
    p: ObservedCopy
    q: ObservedCopy
    other: str
    ada: str
    zoe: str
    bob: str
    carol: str
    word: str

    @property
    def org(self) -> str:
        return self.p.org

    @property
    def ns(self) -> str:
        return self.p.namespace

    def session(self, person: str, namespace: str = "") -> str:
        """A person's own primary sign-in session on the collection, or on `namespace`."""
        return str(
            self.mint(
                org=self.org,
                namespaces=[namespace or self.ns],
                roles=["viewer"],
                subject=person,
                is_service_account=False,
                session_id=f"s-{uuid.uuid4().hex[:8]}",
                first_party=True,
            )
        )

    def personal(self, person: str) -> str:
        """A token the person created for the collection, which reads as them."""
        return mint_token(
            f"pat:{uuid.uuid4().hex[:8]}",
            self.org,
            [self.ns],
            ["viewer"],
            creator=person,
            reads_as_creator=True,
            ttl_seconds=600,
        )

    def service(self, role: str = "viewer") -> str:
        """A service token that reads, or with `role` administers, the collection."""
        return str(self.mint(org=self.org, namespaces=[self.ns], roles=[role]))

    async def post(
        self, token: str, op: str, body: dict[str, Any], namespace: str = ""
    ) -> httpx.Response:
        return await self.client.post(
            f"/v1/{op}",
            json={"org": self.org, "namespace": namespace or self.ns, **body},
            headers={"Authorization": f"Bearer {token}"},
            timeout=60.0,
        )

    async def search(self, token: str, namespace: str = "", **extra: Any) -> dict[str, Any]:
        body = {
            "query": self.word,
            "top_k": 10,
            "search_mode": "lexical",
            "namespace_scope": "this",
            "coverage": "full",
            **extra,
        }
        r = await self.post(token, "knowledge.search", body, namespace)
        assert r.status_code == 200, r.text[:400]
        return dict(r.json())

    async def section(self, token: str) -> dict[str, Any]:
        """The knowledge section of a `search.query` of the collection."""
        body = {
            "query": self.word,
            "sections": ["knowledge"],
            "namespace_scope": "this",
            "min_similarity": 0,
        }
        r = await self.post(token, "search.query", body)
        assert r.status_code == 200, r.text[:400]
        return dict(r.json()["knowledge"])

    async def listed(self, token: str) -> set[str]:
        r = await self.post(token, "knowledge.list", {"limit": 100})
        assert r.status_code == 200, r.text[:400]
        return {row["source_uri"] for row in r.json()["rows"]}

    async def opened(self, token: str, uri: str) -> bool:
        r = await self.post(token, "knowledge.get", {"source_uri": uri})
        assert r.status_code in (200, 404), r.text[:400]
        return r.status_code == 200 and r.json().get("found") is not False

    async def reads(self, token: str) -> dict[str, set[str]]:
        """Which of the two copies each path serves `token`."""
        copies = {self.p.public_uri, self.q.public_uri}
        found = {hit["source_uri"] for hit in (await self.search(token))["results"]}
        sectioned = {hit["source_uri"] for hit in (await self.section(token))["results"]}
        return {
            "knowledge.search": found & copies,
            "search.query": sectioned & copies,
            "knowledge.list": await self.listed(token) & copies,
            "knowledge.get": {uri for uri in sorted(copies) if await self.opened(token, uri)},
        }


@pytest_asyncio.fixture
async def world(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Callable[..., str]
) -> AsyncIterator[World]:
    set_query_tag("test.observed_reads")
    mirrored_sources_on(monkeypatch)
    tag = uuid.uuid4().hex[:6]
    org, ns, other = unique_org("observed-reads"), f"support-{tag}", f"sales-{tag}"
    ada, zoe, bob, carol = (f"{n}@{tag}.example.com" for n in ("ada", "zoe", "bob", "carol"))
    word = f"harbourboard{tag}"
    async with _in_process.served(monkeypatch) as client:
        from server.core.ch import get_client

        ch = get_client()
        for name in (ns, other):
            await add_namespace(ch, org, name, classification="standard")
        for person in (ada, zoe, bob):
            await add_grant(ch, org, ns, person, "viewer")
        await add_grant(ch, org, other, carol, "viewer")
        p = await _observed_copy.install(org, ns, f"Minutes of the {word} meeting.", [ada])
        q = await _observed_copy.add_copy(p, f"Agenda of the {word} meeting.", [ada, zoe])
        for person in (ada, zoe):
            await _observed_copy.present(p, person)
        yield World(client, mint_test_token, p, q, other, ada, zoe, bob, carol, word)


def _connect_notes(answer: dict[str, Any]) -> list[dict[str, Any]]:
    return list(answer["coverage"].get("connect_to_read") or [])


async def test_each_presenter_reads_what_their_own_listing_holds_on_every_path(
    world: World,
) -> None:
    """Fails when a fresh presenter misses a copy their set names on any path, is served
    one it does not name, or is told to connect to a source they present to, or when a
    reader who does not present is served either copy or is not told to connect."""
    w = world
    expected = {w.ada: {w.p.public_uri, w.q.public_uri}, w.zoe: {w.q.public_uri}, w.bob: set()}
    for person, copies in expected.items():
        token = w.session(person)
        assert await w.reads(token) == dict.fromkeys(PATHS, copies), person
        told = bool(_connect_notes(await w.search(token)))
        assert told is (person == w.bob), person


async def test_a_presenter_s_not_linked_search_leaves_out_the_copy_a_visible_link_reaches(
    world: World, ch_client: Any
) -> None:
    """Fails when ada's `not_linked` search keeps P once a change of the collection fixes
    it: P's list stores no key, so its mirror's candidates are read by its source's tag.
    The control: before the fix the same search finds both copies."""
    from tests.integration import _mirrored_copy
    from tests.integration._item_links import Link, write_links

    w = world
    ada, copies = w.session(w.ada), {w.p.public_uri, w.q.public_uri}

    async def found() -> set[str]:
        answer = await w.search(ada, not_linked={"relations": ["fixes"], "direction": "in"})
        return {hit["source_uri"] for hit in answer["results"]} & copies

    assert await found() == copies
    change = "changes/7.md"
    await _mirrored_copy.document(w.org, w.ns, change, "A change.", title=change)
    write_links(ch_client, w.org, Link(w.ns, change, change, w.p.public_uri))
    assert await found() == {w.q.public_uri}


async def test_a_reader_the_sets_do_not_name_is_told_to_connect_and_never_shown_an_item(
    world: World,
) -> None:
    """Fails when the note to a reader of the collection whose name no set holds names an
    item of the source, its address, its title or its mirror, or counts its items."""
    w = world
    answer = await w.search(w.session(w.bob))
    assert answer["results"] == [], answer
    assert _connect_notes(answer) == [
        {"name": NAME, "namespace": w.ns, "link": connections.connect_url(KIND)}
    ]
    block = json.dumps(answer["coverage"])
    for leaked in (w.p.public_uri, w.q.public_uri, TITLE, w.word, w.p.mirror):
        assert leaked not in block, block


@pytest.mark.parametrize("change", ["stale", "stopped", "never_listed"])
async def test_a_presenter_without_a_fresh_complete_listing_reads_nothing(
    world: World, change: str
) -> None:
    """Fails when a presenter whose last complete listing aged past the bound, who
    stopped, or who never completed a listing finds, lists or reads a copy, or when one
    still presenting is told to connect."""
    w = world
    bound = int(settings.knowledge_source_acl_stale_seconds)
    changes: dict[str, dict[str, Any]] = {
        "stale": {"last_complete_listing_at": datetime.now(UTC) - timedelta(seconds=2 * bound)},
        "stopped": {"state": observed.PresenterState.STOPPED},
        "never_listed": {
            "complete_pass": "",
            "first_listing_state": observed.FirstListingState.IN_PROGRESS,
        },
    }
    await _observed_copy.present(w.p, w.ada, **changes[change])
    ada = w.session(w.ada)
    assert await w.reads(ada) == dict.fromkeys(PATHS, set())
    assert bool(_connect_notes(await w.search(ada))) is (change == "stopped")


async def test_only_a_person_who_reads_the_collection_and_could_present_is_told_to_connect(
    world: World,
) -> None:
    """Fails when bob is not told to connect in his sign-in session or on a token that
    reads as him, or when a service token of the collection or carol, who reads another
    collection alone, is told to connect to the source."""
    w = world
    for who, token in (("session", w.session(w.bob)), ("personal", w.personal(w.bob))):
        notes = _connect_notes(await w.search(token))
        assert [n["name"] for n in notes] == [NAME], (who, notes)
    service = await w.search(w.service())
    assert service["results"] == [] and _connect_notes(service) == [], service
    elsewhere = await w.search(w.session(w.carol, w.other), w.other)
    assert _connect_notes(elsewhere) == [], elsewhere


async def test_an_operator_reading_the_collection_through_a_platform_grant_is_told_nothing(
    world: World,
) -> None:
    """Fails when an operator of another org, on its own sign-in session there and reading
    the collection through a platform grant, is told to connect to the source, which it
    could present to only in its own org (`knowledge.source.presenter_set`). It shares
    bob's handle, whom the same search tells."""
    from server.core.ch import get_client

    w = world
    granted = stored_now()
    grant = {
        "org": w.org,
        "namespace": w.ns,
        "subject": f"platform:{w.bob}",
        "role": "viewer",
        "granted_at": granted,
        "granted_by": "owner@example.com",
        "revoked_at": None,
        "expires_at": granted + timedelta(days=1),
        "reason": "support case",
        "version": 1,
        "status": "active",
    }
    await grant_rows(get_client(), [grant])
    operator = w.mint(
        org=unique_org("observed-reads-ops"),
        roles=["viewer", "platform_admin"],
        subject=w.bob,
        is_service_account=False,
        session_id=f"s-{uuid.uuid4().hex[:8]}",
        first_party=True,
    )
    answer = await w.search(operator)
    assert answer["results"] == [] and _connect_notes(answer) == [], answer
    assert [n["name"] for n in _connect_notes(await w.search(w.session(w.bob)))] == [NAME]


async def test_inspect_counts_the_source_s_presenters_by_state(world: World) -> None:
    """Fails when inspect's `observed` counts of the source differ from its presenter
    rows: presenting (fresh, stale, or in their first listing), waiting and stopped."""
    w = world
    stale = datetime.now(UTC) - timedelta(
        seconds=2 * int(settings.knowledge_source_acl_stale_seconds)
    )
    rows: dict[str, dict[str, Any]] = {
        "pam": {"last_complete_listing_at": stale},
        "ian": {
            "complete_pass": "",
            "first_listing_state": observed.FirstListingState.IN_PROGRESS,
            "last_complete_listing_at": presenter_store.NEVER,
        },
        "wes": {"state": observed.PresenterState.WAITING},
        "sam": {"state": observed.PresenterState.STOPPED},
    }
    for name, change in rows.items():
        await _observed_copy.present(w.p, f"{name}@example.com", **change)
    r = await w.post(w.service("admin"), "knowledge.source.inspect", {"name": NAME})
    assert r.status_code == 200, r.text[:400]
    counts = r.json()["observed"]
    # ada and zoe fresh, pam stale, ian listing for the first time; wes waits, sam stopped.
    assert (counts["presenters"], counts["stale"], counts["waiting"], counts["in_progress"]) == (
        4,
        2,
        1,
        1,
    ), counts


async def test_the_list_and_inspect_state_one_rule_for_a_source_of_each_path(
    world: World,
) -> None:
    """Fails when `knowledge.source.list` and `knowledge.source.inspect` disagree on who
    reads a source, or when a path's source states another rule than its own: per item,
    collection-wide with its acknowledgement, own account and observed."""
    from server.knowledge.store import sources as source_store

    w = world
    acknowledged = "2026-12-01T09:30:00+00:00"
    added = {
        "drive": domain.KnowledgeSource(
            w.org,
            w.ns,
            "drive",
            "gdrive",
            str(uuid.uuid4()),
            config={"folder_ids": ["1AbCdEfGhIjKlMnOp"]},
            access=domain.MIRRORED_ACCESS,
        ),
        "handbook": domain.KnowledgeSource(
            w.org,
            w.ns,
            "handbook",
            "gdrive",
            str(uuid.uuid4()),
            config={"folder_ids": ["1QrStUvWxYz012345"]},
            collection_wide_ack={"by": w.ada, "at": acknowledged, "reader_count": 3},
        ),
        "own-pages": domain.KnowledgeSource(
            w.org,
            w.ns,
            "own-pages",
            "notion",
            str(uuid.uuid4()),
            access=domain.MIRRORED_ACCESS,
            credential_mode="connected",
            owner_subject=w.ada,
        ),
    }
    for src in added.values():
        await source_store.insert_source(src)
    admin = w.service("admin")
    r = await w.post(admin, "knowledge.source.list", {})
    assert r.status_code == 200, r.text[:400]
    listed = {s["name"]: s["access_rule"] for s in r.json()["sources"]}
    expected = {
        "drive": domain.POLICY_SOURCE_PERMISSION_CHECKED,
        "handbook": domain.POLICY_COLLECTION_WIDE,
        "own-pages": domain.POLICY_OWNER_ONLY,
        NAME: domain.POLICY_PRESENTERS_LISTED,
    }
    for name, policy in expected.items():
        seen = await w.post(admin, "knowledge.source.inspect", {"name": name})
        assert seen.status_code == 200, (name, seen.text[:400])
        assert seen.json()["access_rule"] == listed[name], name
        assert listed[name]["reader_policy"] == policy, (name, listed[name])
    words = {name: domain.WHO_READS[policy] for name, policy in expected.items()}
    assert words == {
        "drive": "Per item",
        "handbook": "Collection-wide",
        "own-pages": "Own account",
        NAME: "Observed",
    }
    wide = listed["handbook"]
    assert datetime.fromisoformat(wide["acknowledged_at"]) == datetime.fromisoformat(acknowledged)
    assert wide["reader_count"] == 3
    assert domain.LIMIT_SINGLE_PRESENTER_ITEMS_HELD in listed[NAME]["limits"]
