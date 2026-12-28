# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""An upstream that rate-limits a namespace's sources, then fails, then answers again, on
the test's own ClickHouse, with the server in this process on a loopback port.

The namespace holds a shared document source over a folder store answered here, and a
live source whose leg runner is scripted. The store's rate limit pauses the source's
budget in every process: another process that draws on it as a live principal is refused
until the pause ends, and the org's list of every source shows the pause. A live search
meanwhile reads its live leg rate-limited, keeps its indexed hits and says it is
incomplete; once the live pause ends, three failing legs open the live source's breaker,
which the next search and the org's list of live legs read open. The store then fails
every document's export after a listing that answers: the source's turns fail, its
documents are given up as dependency failures, no copy is retired, and the owner's
webhook gets one signed `ok > failed`. Once the store answers, a retry of the dependency
failures, asked through the op Health -> Sources sends and through `loom knowledge source
sync-now --retry`, re-queues what the org's list counts; the next turn writes every
changed document, the webhook gets one `failed > ok`, and both principals draw on the
recovered budget. Each answer is read through its op's output model."""

from __future__ import annotations

import asyncio
import dataclasses
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from server.cli import app as cli_app
from server.clients import upstream_draw
from server.core import instances, upstream_budget
from server.core.ch import get_client
from server.knowledge.api.models_source_health import (
    OrgLiveRow,
    OrgSourceRow,
    SourceListOrgOutput,
)
from server.knowledge.api.models_sources import (
    FailedCountsOut,
    KnowledgeSourceInspectOutput,
    KnowledgeSourceListOutput,
    KnowledgeSourceSync,
    KnowledgeSourceSyncNowInput,
    KnowledgeSourceSyncNowOutput,
)
from server.knowledge.app import source_draw
from server.memory.api.models_loom_search import SearchOutput
from server.memory.workers import webhook_deliver
from server.settings import settings
from tests.fixtures.live.engine import Fail, RateLimit, ScriptedEngine
from tests.integration import broker_fleet
from tests.integration._in_process import listening
from tests.integration._live_targets import LiveTargets, host, live_targets  # noqa: F401
from tests.integration._sources import NAME
from tests.integration.test_live_cards import _search_spec
from tests.integration.test_live_registration_ready import _approved, _registered
from tests.integration.test_memory_webhooks import (
    SECRET,
    Receiver,
    receiver,  # noqa: F401 — fixture reuse
)
from tests.integration.test_source_state_notices import (
    FOLDER,
    OUTAGE,
    Place,
    _ref,
    _transitions,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.slow,
    pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user"),
]

# The live source `_registered` adds, and the leg a search runs on it.
NS, LIVE = "analytics", "events"
LEG = f"live:{NS}/{LIVE}"
DOCUMENTS = 3
# Each document's `modifiedTime` at the store's revisions.
REVISIONS = {1: "2026-01-01T00:00:00.000Z", 2: "2026-01-02T00:00:00.000Z"}
NO_FAILURES = FailedCountsOut(item=0, dependency=0, queued=0)
# The `Retry-After` the store and the live leg answer: long enough for another process to
# start and draw within it.
PAUSE_S = 30
BOT = "live:bot0"
QUERY = "runbook cache warm"
RETRY = {"name": NAME, "retry": ["dependency"]}
# How long the breaker's audit rows, written in the background, may take to be read; the
# list caches its leg states for 15 s.
LANDED_S = 45.0


class Folder:
    """A shared folder of native documents at `revision`, logging each call's time. With
    `throttled`, its next call is answered 429 with `PAUSE_S` to wait, at `throttled_at`;
    while `exports_down`, each document's export is answered 503 with `OUTAGE`, and the
    folder and its listing still answer."""

    def __init__(self) -> None:
        self.ids: list[str] = []
        self.revision = 1
        self.throttled = False
        self.throttled_at = 0.0
        self.exports_down = False
        self.calls: list[float] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))
        for _ in range(DOCUMENTS):
            self.add()

    def add(self) -> None:
        self.ids.append(f"1{uuid.uuid4().hex}")

    async def answer(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(time.time())
        if self.throttled:
            self.throttled, self.throttled_at = False, self.calls[-1]
            return httpx.Response(429, headers={"Retry-After": str(PAUSE_S)})
        path = request.url.path
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            return httpx.Response(200, json={"files": [self.listed(i) for i in self.ids]})
        file_id = path.split("/")[-2] if path.endswith("/export") else ""
        if file_id not in self.ids:
            return httpx.Response(404)
        if self.exports_down:
            return httpx.Response(503, text=OUTAGE)
        n = self.ids.index(file_id)
        return httpx.Response(200, text=f"# Runbook {n}\n\nRevision {self.revision} {QUERY}.\n")

    def listed(self, file_id: str) -> dict[str, str]:
        return {
            "id": file_id,
            "name": f"Runbook {self.ids.index(file_id)}",
            "mimeType": "application/vnd.google-apps.document",
            "modifiedTime": REVISIONS[self.revision],
            "webViewLink": f"https://docs.example.com/document/d/{file_id}/edit",
        }


@pytest.fixture
async def folder(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Folder]:
    from server.clients import gdrive

    async def token(account: Any) -> str:
        return "tok"

    f = Folder()
    monkeypatch.setattr(gdrive, "access_token", token)
    monkeypatch.setattr(gdrive, "get_client", lambda: f.client)
    yield f
    await f.client.aclose()


@dataclasses.dataclass
class Journey:
    """The namespace's place, the server's URL, and the live source's scripted runner."""

    place: Place
    url: str
    engine: ScriptedEngine

    async def read[M: BaseModel](self, op: str, model: type[M], **body: Any) -> M:
        """`op`'s answer to the namespace's admin, read through `model`, its output model."""
        r = await self.place.client.post(
            f"/v1/{op}",
            json={"org": self.place.org, **body},
            headers={"authorization": f"Bearer {self.place.token}"},
        )
        assert r.status_code == 200, (op, r.status_code, r.text[:800])
        return model.model_validate(r.json())

    async def sync(self) -> KnowledgeSourceSync:
        """The source's sync block, as `knowledge.source.list` shows it."""
        listed = await self.read("knowledge.source.list", KnowledgeSourceListOutput, namespace=NS)
        [entry] = [e for e in listed.sources if e.name == NAME]
        return entry.sync

    async def row(self) -> OrgSourceRow:
        """The source's row in the org's list of every source, which Health -> Sources
        shows."""
        page = await self.read("knowledge.source.list_org", SourceListOrgOutput)
        [row] = [r for r in page.sources if (r.namespace, r.name) == (NS, NAME)]
        return row

    async def copies(self) -> dict[str, str]:
        """Each copy the source serves, by address, with the revision it was written from."""
        seen = await self.read(
            "knowledge.source.inspect", KnowledgeSourceInspectOutput, namespace=NS, name=NAME
        )
        return {d.source_uri: d.source_revision for d in seen.documents}

    async def search(self) -> tuple[SearchOutput, Any]:
        """A live search of the namespace, and its live source's leg."""
        out = await self.read(
            "search.query",
            SearchOutput,
            namespace=NS,
            query=QUERY,
            live=True,
            sections=["knowledge"],
            coverage="full",
            min_similarity=0,
            top_k=20,
        )
        assert out.coverage is not None, out
        [leg] = [g for g in out.coverage.legs if g.leg == f"live:{LIVE}"]
        return out, leg

    async def live_row(self) -> OrgLiveRow:
        """The live source's row in the org's list of live legs once its breaker reads
        open, beating for this process, which holds the breaker, meanwhile."""
        deadline = time.monotonic() + LANDED_S
        while True:
            await instances.beat(get_client())
            page = await self.read("knowledge.source.list_org", SourceListOrgOutput, rows="live")
            rows = [r for r in page.live if (r.namespace, r.name) == (NS, LIVE)]
            if rows and rows[0].breaker == "open":
                return rows[0]
            assert time.monotonic() < deadline, rows
            await asyncio.sleep(0.5)

    async def cli_retry(
        self, capsys: pytest.CaptureFixture[str]
    ) -> tuple[dict[str, Any], KnowledgeSourceSyncNowOutput]:
        """`loom knowledge source sync-now --retry dependency --json` as the namespace's
        admin: the request it sent and its answer."""
        from server.cli import knowledge_source as cli_source
        from server.cli._client import post_op

        sent: list[dict[str, Any]] = []

        def recorded(url: str, op: str, body: dict[str, Any], *rest: Any) -> Any:
            if op == "knowledge.source.sync_now":
                sent.append(body)
            return post_op(url, op, body, *rest)

        argv = ["knowledge", "source", "sync-now", "--namespace", NS, "--org", self.place.org]
        argv += ["--name", NAME, "--retry", "dependency", "--json"]
        argv += ["--server-url", self.url, "--token", self.place.token]
        capsys.readouterr()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(cli_source, "post_op", recorded)
            code = await asyncio.to_thread(cli_app.main, argv)
        out, err = capsys.readouterr()
        assert code == 0, err
        [body] = sent
        return body, KnowledgeSourceSyncNowOutput.model_validate_json(out)


@pytest.fixture
async def journey(
    folder: Folder,
    receiver: Receiver,
    live_targets: LiveTargets,
    ch_client: Any,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Journey]:
    """The server in this process; a live source of the namespace, approved, its runner
    then scripted; the shared document source, whose first turn stored every document;
    and a webhook of the namespace for source notices."""
    from server.live.app import engines

    monkeypatch.setattr(settings, "live_breaker_failures", 3)
    # A principal counts in the budget's fair share while it drew within two leases: long
    # enough here for another process to start and draw beside this one's turn.
    monkeypatch.setattr(settings, "upstream_budget_lease_seconds", 60)
    # This process holds the live breaker: its heartbeat makes it a live process, and
    # serving no traffic it counts in no replica's rate-limit share.
    monkeypatch.setattr(settings, "serves_traffic", False)
    async with (
        listening(monkeypatch, live_hosts=host()) as url,
        httpx.AsyncClient(base_url=url, timeout=60) as client,
    ):
        org, admin, _ = await _registered(client, mint_test_token, live_targets, "readonly_one")
        _, approved = await _approved(client, admin, org, _search_spec(live_targets))
        assert approved.status_code == 200, approved.text[:800]
        engine = ScriptedEngine()
        adapter = dataclasses.replace(engines.ENGINES["clickhouse"], runner=engine)
        monkeypatch.setitem(engines.ENGINES, "clickhouse", adapter)
        token = mint_test_token(
            org=org, namespaces=["*"], roles=["org_admin", "admin"], subject="oa@example.com"
        )
        place = Place(client, token, org, NS)
        await place.subscribe(receiver.url)
        place.add_source(ch_client)
        try:
            yield Journey(place, url, engine)
        finally:
            await instances.beat(get_client(), stopped=True)


def _budget_key(place: Place) -> broker_fleet.Key:
    """The budget the source's calls draw on, as its turns name it."""
    credential = upstream_draw.credential_ref(connection_id="", source_id=place.source_id)
    [method_class] = source_draw.method_classes("gdrive")
    return (place.org, credential, "gdrive", method_class)


def _child_env() -> dict[str, str]:
    """The environment of another process on this process's stores and budget lease."""
    env = broker_fleet.mode_env(settings.storage_authority, settings.pg_dsn)
    return env | {"LOOM_UPSTREAM_BUDGET_LEASE_SECONDS": str(settings.upstream_budget_lease_seconds)}


def _uris(out: SearchOutput) -> set[str]:
    """The addresses of the indexed documents a search's reply kept."""
    return {str(dict(hit).get("source_uri")) for hit in out.knowledge.get("results", [])}


async def test_a_rate_limit_and_an_outage_pause_every_process_notify_once_and_lose_nothing(
    journey: Journey,
    folder: Folder,
    receiver: Receiver,
    capsys: pytest.CaptureFixture[str],
) -> None:
    place, engine = journey.place, journey.engine
    await place.turn()
    synced = await journey.copies()
    assert len(synced) == DOCUMENTS and set(synced.values()) == {REVISIONS[1]}, synced
    # Every document changes upstream, so the next turns must fetch each one again.
    folder.revision = 2

    # The store and the live source answer a rate limit.
    folder.throttled = True
    engine.script(LEG, RateLimit(PAUSE_S), Fail(transient=True))
    await place.turn()
    sync = await journey.sync()
    assert (sync.status, sync.documents_seen, sync.changed) == ("rate_limited", 0, 0), sync
    limited, leg = await journey.search()
    assert leg.state == "rate_limited", leg
    assert leg.retry_after_s is not None and 0 < leg.retry_after_s <= PAUSE_S, leg
    live_until = time.time() + leg.retry_after_s
    assert limited.coverage is not None and limited.coverage.complete is False
    assert _uris(limited) >= set(synced), _uris(limited)

    # Every process pauses: Health -> Sources shows the pause, another process that draws
    # on the budget as a live principal is refused until it ends, and a turn in this one
    # sends nothing.
    row = await journey.row()
    assert row.rate is not None and row.rate.paused_until == sync.paused_until != "", row
    assert (row.state, row.rate.state) == ("paused", "paused"), row
    key = _budget_key(place)
    refused = await asyncio.to_thread(
        broker_fleet.in_process, _child_env(), "draw", key, "live", BOT
    )
    assert (refused["granted"], refused["reason"]) == (False, "paused"), refused
    paused_until = datetime.fromisoformat(sync.paused_until).timestamp()
    assert int(refused["paused_until"]) == int(paused_until), (refused, sync.paused_until)
    await place.turn()
    assert [t for t in folder.calls if folder.throttled_at < t < paused_until] == []
    await asyncio.sleep(max(paused_until, live_until) - time.time() + 1)

    # The store fails every export after a listing that answers, and the live source
    # fails. Three failing legs open its breaker, which the next search reads.
    folder.exports_down = True
    await place.turn()
    for _ in range(3):
        _, leg = await journey.search()
        assert (leg.state, leg.reason) == ("unavailable", "upstream_error"), leg
    partial, leg = await journey.search()
    assert (leg.state, leg.reason) == ("unavailable", "breaker_open"), leg
    assert partial.coverage is not None and partial.coverage.complete is False
    assert _uris(partial) >= set(synced), _uris(partial)
    assert (await journey.live_row()).opened_at is not None
    # A runbook is added meanwhile, and two more turns give the others up: each failed
    # its fetch three times while the store answered the check of its outage.
    folder.add()
    await place.turn()
    await place.turn()
    down = await journey.row()
    assert down.status == "failed", down
    assert down.failed_counts == FailedCountsOut(item=0, dependency=DOCUMENTS, queued=1), down
    assert await journey.copies() == synced
    await place.deliver(receiver, 1)
    assert _transitions(receiver) == [("ok", "failed")]

    # The store answers again. The admin retries the dependency failures, through the op
    # Health -> Sources sends and through the CLI, and each re-queues what the row counts.
    folder.exports_down = False
    requeued = {"dependency": DOCUMENTS}
    asked = await journey.read(
        "knowledge.source.sync_now", KnowledgeSourceSyncNowOutput, namespace=NS, **RETRY
    )
    assert asked.requeued == requeued, asked
    sent, answered = await journey.cli_retry(capsys)
    health = KnowledgeSourceSyncNowInput.model_validate(
        {"org": place.org, "namespace": NS, **RETRY}
    )
    assert KnowledgeSourceSyncNowInput.model_validate(sent) == health, sent
    assert answered.requeued == requeued, answered
    await place.turn()
    await place.deliver(receiver, 2)
    # One more pass sends nothing more.
    await webhook_deliver.deliver_once(
        env={_ref(place.org): SECRET}, org=place.org, namespace=place.ns
    )
    drawn = await asyncio.to_thread(broker_fleet.in_process, _child_env(), "draw", key, "live", BOT)
    assert drawn["granted"] is True, drawn

    # Health state: the row reads ok with no failure. One notice each way, each signed
    # once. Fair share: the sync turns and the live principal both drew on the recovered
    # budget. No lost or retired item: every copy is served at the store's new revision,
    # the runbook added during the outage with them.
    assert _transitions(receiver) == [("ok", "failed"), ("failed", "ok")]
    assert len({e["event_id"] for e in receiver.events()}) == 2
    row = await journey.row()
    assert (row.status, row.state, row.failed_counts) == ("ok", "current", NO_FAILURES), row
    found = await upstream_budget.states_for(place.org, [key[1:]])
    [state] = found[key[1:3]]
    assert state.paused_until is None and state.principals == 2, state
    served = await journey.copies()
    assert len(served) == DOCUMENTS + 1 and set(synced) < set(served), served
    assert set(served.values()) == {REVISIONS[2]}, served
