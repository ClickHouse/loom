"""A native source set to withhold, on the test's own ClickHouse, through the real HTTP
transport in this process on a server that requires a token: the action is set with
`knowledge.source.update`, and while the source's newest clocks row holds a deletion time
past its bound, a search, `knowledge.get`, grep, a folder list, the list, inspect,
`knowledge.source.inspect` and the worklist's stale sections and drafts leave its
documents out and keep another source's in the namespace. A clocks row 1,900 s old whose
deletion time is within its bound serves them; `flag` serves them and shows the clock
`behind`; a search of a namespace read through its vector index scans it and names it
`filtered`; and a source removed and added again under the same name is served while the
removed source's card still holds `withhold`.

A defect these fail on: a read that serves a withheld source's document, or one that
leaves out another source's; a withhold judged from the age of the clocks row rather than
its deletion time; `flag` that withholds; a withheld namespace read through its index; and
a removed source's card that counts for a source added again under its name.

The clocks rows are written as the governance refresh writes them, and this process's
withhold answers are dropped after each write, so the next read sees it.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core.ch import get_client
from server.knowledge.app import catalog_stats, copy_freshness, vector_index_read
from server.knowledge.domain import modes
from server.knowledge.domain.drafts import DraftRow
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import document_drafts, sources
from tests.integration import _vector_index
from tests.integration._catalog import served as served  # the fixture
from tests.integration._mirrored_copy import document
from tests.integration._resources import unique_org

NS = "handbook"
TEXT = "kiln firing log shelves before dusk"
WIKI_DOC, NOTES_DOC = "kb/wiki-firing.md", "kb/notes-firing.md"
BOUND_S = 3_600


@pytest.fixture(autouse=True)
def _fresh_answers() -> Iterator[None]:
    """Each test starts with no kept withhold answer and no failed index read."""
    copy_freshness.reset()
    vector_index_read.reset_skips()
    yield
    copy_freshness.reset()


class _World:
    """One org whose namespace holds the native sources `wiki` and `notes`, one document
    each, an admin's and a viewer's token, and the client of the server in this process."""

    def __init__(self, http: httpx.AsyncClient, mint: Any, label: str) -> None:
        self.http, self.org = http, unique_org(label)
        self.admin = self._token(mint, "admin")
        self.viewer = self._token(mint, "viewer")
        self.ids: dict[str, str] = {}

    def _token(self, mint: Any, role: str) -> str:
        return str(
            mint(
                org=self.org,
                namespaces=[NS],
                roles=[role],
                subject=f"{role}@example.com",
                is_service_account=False,
                session_id=str(uuid.uuid4()),
            )
        )

    async def post(self, op: str, bearer: str = "", **body: Any) -> httpx.Response:
        return await self.http.post(
            f"/v1/{op}",
            json={"org": self.org, "namespace": NS, **body},
            headers={"Authorization": f"Bearer {bearer or self.viewer}"},
            timeout=60.0,
        )

    async def op(self, op: str, bearer: str = "", **body: Any) -> dict[str, Any]:
        r = await self.post(op, bearer, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
        return dict(r.json())

    async def source(self, name: str, uri: str) -> None:
        """The native source `name`, shown to every reader of the namespace, and its one
        document at `uri`, written by its sync."""
        self.ids[name] = str(uuid.uuid4())
        await sources.insert_source(
            KnowledgeSource(
                org=self.org,
                namespace=NS,
                name=name,
                kind="recording",
                source_id=self.ids[name],
                created_at=datetime.now(UTC).replace(microsecond=0) - timedelta(days=1),
                active=True,
            )
        )
        await document(
            self.org,
            NS,
            uri,
            f"{TEXT} in the {name}",
            title=name,
            tags=(f"source:{name}",),
            actor=SYNC_WORKER_ACTOR,
        )

    async def action(self, name: str, action: str) -> dict[str, Any]:
        """Set the source's deletion action through the op, as an admin. A process keeps
        a namespace's withhold answer for a while; this one's is dropped, so the next
        read sees the card."""
        answer = await self.op(
            "knowledge.source.update", self.admin, name=name, deletion_lag_action=action
        )
        assert answer["contract"]["deletion_lag_action"] == action
        copy_freshness.reset()
        return answer

    async def clocks(self, name: str, *, deletion_age_s: int, written_ago_s: int = 60) -> None:
        """A clocks row of the source written `written_ago_s` ago, as the refresh writes
        it, whose deletion time is `deletion_age_s` old against a bound of BOUND_S. This
        process's withhold answers are dropped, so the next read sees it."""
        now = datetime.now(UTC).replace(microsecond=0)
        other = modes.Clock(None, BOUND_S, "not_applicable")
        deletion = modes.Clock(now - timedelta(seconds=deletion_age_s), BOUND_S, "current")
        body = catalog_stats.clocks_body(
            modes.Clocks(other, other, other, deletion), incident_at=None, items=None, counts=None
        )
        await catalog_store.write_stats(
            [
                catalog_store.stat_row(
                    self.org,
                    NS,
                    self.ids[name],
                    home_namespace=NS,
                    source_name=name,
                    kind="clocks",
                    computed_at=now - timedelta(seconds=written_ago_s),
                    body=json.dumps(body),
                )
            ]
        )
        copy_freshness.reset()

    async def searched(self, **more: Any) -> set[str]:
        answer = await self.op(
            "knowledge.search", query=TEXT, top_k=20, namespace_scope="this", **more
        )
        return {hit["source_uri"] for hit in answer["results"]}

    async def listed(self, **more: Any) -> set[str]:
        return {row["source_uri"] for row in (await self.op("knowledge.list", **more))["rows"]}

    async def every_read(self) -> dict[str, set[str]]:
        """The documents each read serves the viewer."""
        grep = await self.op("knowledge.grep", pattern="kiln")
        inspect = await self.op("knowledge.inspect", self.admin, sample_limit=10)
        got = {
            uri
            for uri in (WIKI_DOC, NOTES_DOC)
            if (await self.op("knowledge.get", source_uri=uri))["found"]
        }
        sourced = {
            doc["source_uri"]
            for name in ("wiki", "notes")
            for doc in (await self.op("knowledge.source.inspect", name=name))["documents"]
        }
        return {
            "search": await self.searched(),
            "lexical search": await self.searched(search_mode="lexical"),
            "get": got,
            "grep": {line["source_uri"] for line in grep["lines"]},
            "folder": await self.listed(delimiter="/", uri_prefix=["kb/"]),
            "list": await self.listed(limit=100),
            "inspect": {doc["source_uri"] for doc in inspect["listed"]},
            "source inspect": sourced,
        }


async def _world(served: Any, mint: Any, label: str) -> _World:
    world = _World(served, mint, label)
    await world.source("wiki", WIKI_DOC)
    await world.source("notes", NOTES_DOC)
    return world


async def test_a_source_past_its_deletion_bound_is_left_out_of_every_read(
    served: Any, mint_test_token: Any
) -> None:
    world = await _world(served, mint_test_token, "withhold-reads")
    both = {WIKI_DOC, NOTES_DOC}
    before = await world.every_read()
    assert before == dict.fromkeys(before, both)

    await world.action("wiki", "withhold")
    await world.clocks("wiki", deletion_age_s=BOUND_S + 600)
    for read, found in (await world.every_read()).items():
        assert found == {NOTES_DOC}, read
    # The withheld document is answered as an address that holds nothing.
    gone = await world.op("knowledge.get", source_uri=WIKI_DOC)
    absent = await world.op("knowledge.get", source_uri="kb/absent.md")
    assert gone == {**absent, "source_uri": WIKI_DOC} and not gone["found"]
    # The contract view shows the action, and nothing was deleted: `flag` serves the
    # document again.
    inspected = await world.op("knowledge.source.inspect", world.admin, name="wiki")
    assert inspected["contract"]["deletion_lag_action"] == "withhold"
    await world.action("wiki", "flag")
    await world.clocks("wiki", deletion_age_s=BOUND_S + 600)
    assert await world.listed(limit=100) == both


async def test_the_worklist_leaves_out_the_marks_and_drafts_of_a_withheld_source(
    served: Any, mint_test_token: Any
) -> None:
    world = await _world(served, mint_test_token, "withhold-worklist")
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    for uri in (WIKI_DOC, NOTES_DOC):
        await get_client().execute(
            "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key,"
            " cause, mark_id, worst_state, opened_at, changed_at, version) SELECT {o:String},"
            " {n:String}, {u:String}, 's1', 'code', generateUUIDv4(), 'changed', now64(3),"
            " now64(3), 1",
            {"o": world.org, "n": NS, "u": uri},
        )
        await document_drafts.insert([_draft(world.org, uri, now)])

    async def waiting() -> dict[str, tuple[int, set[str]]]:
        answer = await world.op(
            "namespace.worklist", world.admin, kinds=["stale_section", "document_draft"]
        )
        totals = {k["kind"]: k["total"] for k in answer["kinds"]}
        return {
            kind: (totals[kind], {e["target_key"] for e in answer["entries"] if e["kind"] == kind})
            for kind in ("stale_section", "document_draft")
        }

    both = {WIKI_DOC, NOTES_DOC}
    assert await waiting() == {"stale_section": (2, both), "document_draft": (2, both)}
    await world.action("wiki", "withhold")
    await world.clocks("wiki", deletion_age_s=BOUND_S + 600)
    only = {NOTES_DOC}
    assert await waiting() == {"stale_section": (1, only), "document_draft": (1, only)}


def _draft(org: str, uri: str, now: datetime) -> DraftRow:
    """An agent's open draft of the document at `uri`, which is at revision 0."""
    content = f"{TEXT}, revised"
    return DraftRow(
        org=org,
        namespace=NS,
        source_uri=uri,
        draft_id=str(uuid.uuid4()),
        agent="docs-bot",
        user_id="-",
        session_id="-",
        actor="agent:docs-bot",
        token_creator="",
        title="draft",
        description="",
        content=content,
        tags=(),
        metadata="{}",
        source_class="derived",
        content_sha256="a" * 64,
        change_note="",
        base_revision=0,
        replaces=(),
        derived_from="",
        state="open",
        state_note="",
        decided_by="",
        decided_channel="",
        decided_at=None,
        published_revision=0,
        clears=(),
        keeps_open=(),
        anchor_commits=(),
        created_at=now,
        updated_at=now,
        version=1,
        bytes=len(content.encode()),
    )


async def test_a_clocks_row_within_its_bound_serves_the_source_however_old(
    served: Any, mint_test_token: Any
) -> None:
    world = await _world(served, mint_test_token, "withhold-within")
    await world.action("wiki", "withhold")
    # Written 1,900 s ago, its deletion time 2,000 s old against a 3,600 s bound.
    await world.clocks("wiki", deletion_age_s=2_000, written_ago_s=1_900)
    assert await world.listed(limit=100) == {WIKI_DOC, NOTES_DOC}
    assert await world.searched() == {WIKI_DOC, NOTES_DOC}


async def test_flag_serves_the_source_and_shows_the_clock_behind(
    served: Any, mint_test_token: Any
) -> None:
    world = await _world(served, mint_test_token, "withhold-flag")
    await world.action("wiki", "flag")
    await world.clocks("wiki", deletion_age_s=BOUND_S + 600)
    assert await world.listed(limit=100) == {WIKI_DOC, NOTES_DOC}
    assert await world.searched() == {WIKI_DOC, NOTES_DOC}
    catalog = await world.op("knowledge.catalog", world.admin)
    (card,) = [c for c in catalog["sources"] if c["name"] == "wiki"]
    assert card["clocks"]["deletion"]["state"] == "behind"

    await world.action("wiki", "withhold")
    catalog = await world.op("knowledge.catalog", world.admin)
    (card,) = [c for c in catalog["sources"] if c["name"] == "wiki"]
    assert card["clocks"]["deletion"]["state"] == "withheld"
    assert await world.listed(limit=100) == {NOTES_DOC}


async def test_a_search_scans_an_indexed_namespace_while_a_source_is_withheld(
    served: Any, mint_test_token: Any
) -> None:
    world = _World(served, mint_test_token, "withhold-index")
    await _vector_index.set_method(world.org, NS)
    await world.source("wiki", WIKI_DOC)
    await world.source("notes", NOTES_DOC)
    model = await _model(world.org)
    await _vector_index.build_until_ready(world.org, NS, model=model)

    semantic: dict[str, Any] = {"search_mode": "semantic", "collapse_sections": False}
    through = await world.op(
        "knowledge.search", query=TEXT, top_k=5, namespace_scope="this", **semantic
    )
    assert through["vector_methods"] == ["hnsw"] and through["vector_index_skipped"] == []

    await world.action("wiki", "withhold")
    await world.clocks("wiki", deletion_age_s=BOUND_S + 600)
    scanned = await world.op(
        "knowledge.search", query=TEXT, top_k=5, namespace_scope="this", **semantic
    )
    assert scanned["vector_methods"] == ["brute_force"]
    assert scanned["vector_index_skipped"] == [{"namespace": NS, "reason": "filtered"}]
    assert {hit["source_uri"] for hit in scanned["results"]} == {NOTES_DOC}


async def _model(org: str) -> str:
    row = await get_client().query_one(
        "SELECT any(embedding_model) AS model FROM loom.chunks WHERE org = {org:String}",
        {"org": org},
    )
    assert row is not None
    return str(row["model"])


async def test_a_source_removed_and_added_again_under_its_name_is_served(
    served: Any, mint_test_token: Any
) -> None:
    world = await _world(served, mint_test_token, "withhold-readd")
    await world.action("wiki", "withhold")
    await world.clocks("wiki", deletion_age_s=BOUND_S + 600)
    assert await world.listed(limit=100) == {NOTES_DOC}

    removed = await world.post("knowledge.source.remove", world.admin, name="wiki", confirm="wiki")
    assert removed.status_code == 200, removed.text[:500]
    # The removal writes the card back blank, `flag`; a build a release behind writes it
    # without the column, which keeps `withhold`.
    old = world.ids["wiki"]
    version = await catalog_store.card_next_version(world.org, NS, "wiki", old)
    await catalog_store.write_card(
        catalog_store.card_row(
            None,
            world.org,
            NS,
            "wiki",
            source_id=old,
            changes={"deletion_lag_action": "withhold"},
            actor="admin@example.com",
            version=version,
        )
    )
    cards = await catalog_store.withholding_cards(world.org, [NS], limit=10)
    assert cards == [(NS, "wiki", old)]
    await world.source("wiki", WIKI_DOC)
    # The new source has no clocks row: the removed source's card, were it to count for
    # it, would withhold it. The answer this process kept is dropped for the next read.
    copy_freshness.reset()
    assert await world.listed(limit=100) == {WIKI_DOC, NOTES_DOC}
    assert await world.searched() == {WIKI_DOC, NOTES_DOC}
