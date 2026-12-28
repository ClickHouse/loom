"""An observed source's copies through the real routes in this process, against the
ClickHouse at LOOM_CH_HOST: a copy is found by `knowledge.search`, listed by
`knowledge.list` and read by `knowledge.get` for a person its presenter set names while
their own presenter row is presenting with a complete listing within the permission
bound, and for nobody else: not a reader of the collection the set does not name, not a
presenter whose last complete listing aged past the bound, who stopped or who never
completed one, not a service token. A person who could present and does not is told in
the coverage block to connect and present, by the source's name, its collection and where
to connect, never by an item of it; a service token is told nothing.

The server here runs in this process, which turns mirrored sources on and keeps mirror
readiness green. The copy, its presenter set and the presenter rows are written as a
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

from server.core.ch import set_query_tag
from server.knowledge.app import connections
from server.knowledge.domain import observed
from server.settings import settings
from tests.integration import _in_process, _observed_copy
from tests.integration._delegation import add_grant, add_namespace
from tests.integration._observed_copy import KIND, NAME, TITLE, ObservedCopy
from tests.integration._resources import mirrored_sources_on, unique_org

pytestmark = pytest.mark.asyncio


@dataclass
class World:
    """An org whose collection holds an observed source with one copy, named by the
    presenter set of ada alone; ada and bob read the collection, and ada presents with a
    fresh complete listing."""

    client: httpx.AsyncClient
    mint: Callable[..., str]
    copy: ObservedCopy
    ada: str
    bob: str
    word: str

    def session(self, person: str) -> str:
        """A person's own primary sign-in session on the collection."""
        return str(
            self.mint(
                org=self.copy.org,
                namespaces=[self.copy.namespace],
                roles=["viewer"],
                subject=person,
                is_service_account=False,
                session_id=f"s-{uuid.uuid4().hex[:8]}",
                first_party=True,
            )
        )

    def service(self) -> str:
        """A service token that reads the collection."""
        return str(self.mint(org=self.copy.org, namespaces=[self.copy.namespace], roles=["viewer"]))

    async def post(self, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
        return await self.client.post(
            f"/v1/{op}",
            json={"org": self.copy.org, "namespace": self.copy.namespace, **body},
            headers={"Authorization": f"Bearer {token}"},
            timeout=60.0,
        )

    async def search(self, token: str) -> dict[str, Any]:
        body = {
            "query": self.word,
            "top_k": 10,
            "search_mode": "lexical",
            "namespace_scope": "this",
            "coverage": "full",
        }
        r = await self.post(token, "knowledge.search", body)
        assert r.status_code == 200, r.text[:400]
        return dict(r.json())

    async def listed(self, token: str) -> set[str]:
        r = await self.post(token, "knowledge.list", {"limit": 100})
        assert r.status_code == 200, r.text[:400]
        return {row["source_uri"] for row in r.json()["rows"]}

    async def opened(self, token: str) -> int:
        r = await self.post(token, "knowledge.get", {"source_uri": self.copy.public_uri})
        return r.status_code


@pytest_asyncio.fixture
async def world(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Callable[..., str]
) -> AsyncIterator[World]:
    set_query_tag("test.observed_reads")
    mirrored_sources_on(monkeypatch)
    tag = uuid.uuid4().hex[:6]
    org, ns = unique_org("observed-reads"), f"support-{tag}"
    ada, bob, word = f"ada@{tag}.example.com", f"bob@{tag}.example.com", f"harbourboard{tag}"
    async with _in_process.served(monkeypatch) as client:
        from server.core.ch import get_client

        ch = get_client()
        await add_namespace(ch, org, ns, classification="standard")
        for person in (ada, bob):
            await add_grant(ch, org, ns, person, "viewer")
        copy = await _observed_copy.install(org, ns, f"Minutes of the {word} meeting.", [ada])
        await _observed_copy.present(copy, ada)
        yield World(client, mint_test_token, copy, ada, bob, word)


def _connect_notes(answer: dict[str, Any]) -> list[dict[str, Any]]:
    return list(answer["coverage"].get("connect_to_read") or [])


async def test_a_presenter_the_set_names_finds_lists_and_reads_the_copy(world: World) -> None:
    """Fails when a fresh presenter the copy's set names misses it on any path, or is told
    to connect to a source they present to."""
    w = world
    ada = w.session(w.ada)
    answer = await w.search(ada)
    assert {hit["source_uri"] for hit in answer["results"]} == {w.copy.public_uri}, answer
    assert _connect_notes(answer) == []
    assert w.copy.public_uri in await w.listed(ada)
    assert await w.opened(ada) == 200


async def test_a_reader_the_set_does_not_name_is_told_to_connect_and_never_shown_the_item(
    world: World,
) -> None:
    """Fails when a reader of the collection the set does not name finds, lists or reads
    the copy, when they are not told to connect and present, or when the note names an
    item of the source, its address or its title."""
    w = world
    bob = w.session(w.bob)
    answer = await w.search(bob)
    assert answer["results"] == [], answer
    assert _connect_notes(answer) == [
        {"name": NAME, "namespace": w.copy.namespace, "link": connections.connect_url(KIND)}
    ]
    block = json.dumps(answer["coverage"])
    for leaked in (w.copy.public_uri, TITLE, w.word, w.copy.mirror):
        assert leaked not in block, block
    assert w.copy.public_uri not in await w.listed(bob)
    assert await w.opened(bob) == 404


@pytest.mark.parametrize("change", ["stale", "stopped", "never_listed"])
async def test_a_presenter_without_a_fresh_complete_listing_reads_nothing(
    world: World, change: str
) -> None:
    """Fails when a presenter whose last complete listing aged past the bound, who
    stopped, or who never completed a listing finds, lists or reads the copy, or when one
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
    await _observed_copy.present(w.copy, w.ada, **changes[change])
    ada = w.session(w.ada)
    answer = await w.search(ada)
    assert answer["results"] == [], answer
    assert bool(_connect_notes(answer)) is (change == "stopped"), answer["coverage"]
    assert w.copy.public_uri not in await w.listed(ada)
    assert await w.opened(ada) == 404


async def test_a_service_token_reads_nothing_and_is_told_nothing(world: World) -> None:
    """Fails when a token no person holds reads an observed copy, or is told to connect an
    account it cannot present with."""
    w = world
    service = w.service()
    answer = await w.search(service)
    assert answer["results"] == [] and _connect_notes(answer) == [], answer
    assert w.copy.public_uri not in await w.listed(service)
    assert await w.opened(service) == 404
