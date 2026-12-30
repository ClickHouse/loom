"""Sources read by every reader of their collection that a build before the upgrade stored
without the acknowledgement or the declaration they need, over the real operations in this
process, on a server that requires a token and whose every replica keeps acknowledgements.

With source syncing off, one pass of the retirement worker stores the grace deadline, now
plus `knowledge_collection_wide_ack_grace_days`, on every such source of the org, and a
second pass changes nothing. Until the deadline a source serves, its card names it due by
that deadline and its collection's worklist lists it; with the clock moved past it, it
serves nothing, a reader's search names it in `coverage.source_withheld` and nothing it
holds, and its card and worklist entry say withheld, after a restart too. Two replicas'
passes run together store one deadline, which each answers. An update that touches neither
a source's access nor its declaration is taken before the deadline and after it. A
withheld native source's sync turn still removes the copy of a file deleted upstream and
fetches nothing added or changed, and the acknowledgement that ends the withhold asks for
the full sync that takes them. A worker source past the deadline of its declaration is
refused one over MCP, and serves again once an admin of its collection who did not assign
it declares it over HTTP, its card showing the declaration, who made it and when.

A defect these fail on: a deadline each process computes for itself, or one a pass moves
again; a stamp that waits for the source sync; a source served past its deadline, or one
withheld before it; a note that names a document or its text; a withheld source that keeps
a copy its upstream deleted, or fetches past its deadline; and a declaration of `none`
that lands where no person makes it.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.clients import gdrive
from server.code.app.index.pass_budget import PassBudget
from server.core import instances, org_registry
from server.core.ch import own_write_reads, set_query_tag
from server.core.datetimes import utc_now
from server.core.secrets_at_rest import seal
from server.knowledge.app import (
    collection_wide_ack,
    copy_freshness,
    source_retirements,
    source_sync,
)
from server.knowledge.domain import exposure
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.sources import (
    NAMESPACE_ACCESS,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
)
from server.knowledge.store import documents, sources
from server.settings import settings
from tests.integration import _in_process
from tests.integration._mirrored_copy import document
from tests.integration._resources import unique_org
from tests.integration._sources import ATTESTED

NS = "handbook"
LEDGER, NOTES = "ledger", "notes"
WORD = "quarrystone"
DOC = "kb/quarry-ledger.md"
ADMIN = "ana@example.com"
# An admin of the collection who did not assign its worker source.
OTHER_ADMIN = "cy@example.com"
# The shared folder the synced ledger reads, and a service account key its credential seals.
FOLDER = "1QuArRyLeDgErFoLdEr"
KEY = '{"type": "service_account", "client_email": "a@b", "private_key": "k"}'


@pytest.fixture(autouse=True)
def _fresh_process() -> Iterator[None]:
    """Each test starts as a new process: no kept withhold answer. A retirement pass run
    outside the worker supervisor reads no stored cursor, so its stamps read from the
    start of the registry."""
    copy_freshness.reset()
    yield
    copy_freshness.reset()


def _upgraded(monkeypatch: pytest.MonkeyPatch, org: str) -> None:
    """Every replica keeps acknowledgements, source syncing is off, and the stamp pass
    takes the org `org` alone, with time to read past every other test's sources."""

    fleet_state = instances.fleet_state_cached

    async def ack_kept(migration: int) -> bool | None:
        # This process sends no heartbeat: the acknowledgement mark holds for every replica.
        if migration == exposure.COLLECTION_WIDE_ACK_MIGRATION:
            return True
        return await fleet_state(migration)

    async def none_refused() -> list[str]:
        return []

    monkeypatch.setattr(instances, "fleet_state_cached", ack_kept)
    monkeypatch.setattr(settings, "knowledge_source_sync_enabled", False)
    monkeypatch.setattr(org_registry, "work_refused", none_refused)
    monkeypatch.setattr(org_registry, "takes_work", lambda o, refused: o == org)
    monkeypatch.setattr(source_retirements, "STAMP_SECONDS", 120.0)


@dataclass
class _World:
    """One org's calls to the server in this process: an admin's of the namespace, the
    registrant of its worker source, and a reader's."""

    http: httpx.AsyncClient
    org: str
    mint: Callable[..., str]

    def token(self, subject: str, *roles: str) -> str:
        return str(
            self.mint(
                org=self.org,
                namespaces=[NS],
                roles=list(roles),
                subject=subject,
                is_service_account=False,
                session_id=uuid.uuid4().hex,
                first_party=True,
            )
        )

    @property
    def admin(self) -> str:
        return self.token(ADMIN, "admin", "writer")

    async def post(self, token: str, op: str, **body: Any) -> httpx.Response:
        return await self.http.post(
            f"/v1/{op}",
            json={"org": self.org, "namespace": NS, **body},
            headers={"Authorization": f"Bearer {token}"},
            timeout=60.0,
        )

    async def op(self, token: str, op: str, **body: Any) -> dict[str, Any]:
        r = await self.post(token, op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
        return dict(r.json())

    async def mcp(self, token: str, op: str, **body: Any) -> dict[str, Any]:
        """The tool result of a `loom_op` call of `op` over MCP."""
        arguments = {"org": self.org, "namespace": NS, **body}
        call = {"name": "loom_op", "arguments": {"op": op, "arguments": arguments}}
        r = await self.http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        assert r.status_code == 200, r.text[:400]
        reply = r.json()
        assert "result" in reply, json.dumps(reply)[:400]
        return dict(reply["result"])

    async def rule(self, name: str) -> dict[str, Any]:
        """The source's access rule as its card reads it."""
        inspected = await self.op(self.admin, "knowledge.source.inspect", name=name)
        return dict(inspected["access_rule"])

    async def due(self, kind: str) -> list[tuple[str, str]]:
        """(source, state) of each entry of `kind` in the namespace's worklist."""
        answer = await self.op(self.admin, "namespace.worklist", kinds=[kind])
        return [(e["target_key"], e["state"]) for e in answer["entries"] if e["kind"] == kind]

    async def declarer(self, name: str) -> str | None:
        """Who the card names as the maker of the source's declaration, once the audit row
        of the call that stored it lands: a call's audit row is written after it answers."""
        for _ in range(50):
            if by := (await self.rule(name)).get("upstream_rights_by"):
                return str(by)
            await asyncio.sleep(0.2)
        return None

    async def searched(self) -> dict[str, Any]:
        """A reader's search for the ledger's text, as the next request reads the gate."""
        copy_freshness.reset()
        return await self.op(
            self.token("bob@example.com", "viewer"),
            "knowledge.search",
            query=WORD,
            search_mode="lexical",
            namespace_scope="this",
            top_k=20,
            coverage="full",
        )


async def _native(org: str) -> None:
    """The native source LEDGER of NS, read by every reader of it, over an upstream that
    restricts items, stored as a build before the upgrade stored it: due an acknowledgement
    it does not hold, with no deadline; and its one document, written by its sync."""
    src = KnowledgeSource(
        org=org,
        namespace=NS,
        name=LEDGER,
        kind="gdrive",
        source_id=str(uuid.uuid4()),
        created_at=datetime.now(UTC).replace(microsecond=0) - timedelta(days=1),
        items=[{"type": "folder", "id": "folder-1"}],
        active=True,
    )
    assert collection_wide_ack.state(src) == "ack_due" and not src.ack_due_at
    await sources.insert_source(src)
    await document(
        org,
        NS,
        DOC,
        f"The {WORD} ledger of the east pit.",
        title="Quarry ledger",
        tags=(f"source:{LEDGER}",),
        actor=SYNC_WORKER_ACTOR,
    )


async def _assigned(org: str) -> None:
    """The worker source NOTES of NS, read by every reader of it, assigned by ADMIN and
    stored as a build before the upgrade stored it: no declaration of its upstream's
    rights, and no deadline."""
    row = encode_assigned_source(
        org=org,
        namespace=NS,
        name=NOTES,
        source_id=str(uuid.uuid4()),
        worker_subject="sa:fleet:scout",
        registrant=ADMIN,
        access=NAMESPACE_ACCESS,
        config=AssignedSourceConfig(
            version=1,
            reader="pages",
            ref="notes-1",
            generation=1,
            profile_digest="ab" * 32,
            selection="selected",
            changed_since=True,
            max_documents=40,
            paused=True,
        ),
        items=(AssignedItem(id="page-1"),),
    )
    assert collection_wide_ack.state(row) == "declaration_due" and not row.ack_due_at
    await sources.insert_assigned_source(row)


def _file_uri(file_id: str) -> str:
    return f"https://docs.example.com/document/d/{file_id}/edit"


class _Drive:
    """The synced ledger's shared folder upstream, every answer written here: its files by
    id, each (modified time, text), and the ids whose text a turn fetched."""

    def __init__(self, files: dict[str, tuple[str, str]]) -> None:
        self.files = files
        self.fetched: list[str] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/drive/v3/files/{FOLDER}":
            return httpx.Response(200, json={"mimeType": "application/vnd.google-apps.folder"})
        if path == "/drive/v3/files":
            # Every listing gets every file, whatever its query asks for.
            listed = [
                {
                    "id": file_id,
                    "name": f"Ledger {file_id[:8]}",
                    "mimeType": "application/vnd.google-apps.document",
                    "modifiedTime": modified,
                    "webViewLink": _file_uri(file_id),
                }
                for file_id, (modified, _) in self.files.items()
            ]
            return httpx.Response(200, json={"files": listed})
        if path.endswith("/export"):
            file_id = path.split("/")[-2]
            self.fetched.append(file_id)
            if file_id in self.files:
                return httpx.Response(200, text=self.files[file_id][1])
        return httpx.Response(404)


async def _synced_native(org: str) -> KnowledgeSource:
    """The native source LEDGER of NS over the shared folder FOLDER, read by every reader
    of it through its own credential, stored as a build before the upgrade stored it: due
    an acknowledgement it does not hold, with no deadline."""
    src = KnowledgeSource(
        org=org,
        namespace=NS,
        name=LEDGER,
        kind="gdrive",
        source_id=str(uuid.uuid4()),
        created_at=datetime.now(UTC).replace(microsecond=0) - timedelta(days=1),
        items=[{"type": "folder", "id": FOLDER}],
        credential_enc=seal("knowledge_sources.credential", KEY),
        kind_options=ATTESTED,
        active=True,
    )
    assert collection_wide_ack.state(src) == "ack_due" and not src.ack_due_at
    await sources.insert_source(src)
    return src


async def _live(org: str, *file_ids: str) -> dict[str, str]:
    """The text of each live copy of the files `file_ids`, by file id."""
    uris = {_file_uri(file_id): file_id for file_id in file_ids}
    rows = await documents.get_many_by_uris(org, NS, list(uris), own_write=True)
    return {uris[row.source_uri]: row.content for row in rows}


async def _sync_detail(src: KnowledgeSource) -> dict[str, Any]:
    """The source's stored sync state detail."""
    with own_write_reads():
        states = await sources.read_states(src.org, NS, {src.name: src.source_id})
    return dict(json.loads((states.get(src.name) or {}).get("detail") or "{}"))


async def _stored(org: str, name: str) -> KnowledgeSource:
    with own_write_reads():
        held = await sources.get_source(org, NS, name)
    assert held is not None
    return held


def _at(stored: str) -> datetime:
    when = exposure.due_at(stored)
    assert when is not None, stored
    return when


def _answered(value: str) -> datetime:
    """A time as an answer serializes it."""
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _clock_past(monkeypatch: pytest.MonkeyPatch, *due: str) -> None:
    """Move the clock that judges a deadline, the read gate's and the card's, an hour past
    the latest of `due`."""
    later = max(_at(at) for at in due) + timedelta(hours=1)
    for module in (copy_freshness, collection_wide_ack):
        monkeypatch.setattr(module, "utc_now", lambda: later)


def _named(answer: dict[str, Any]) -> set[tuple[str, str]]:
    return {(n["namespace"], n["name"]) for n in answer["coverage"].get("source_withheld", [])}


async def test_a_source_stored_due_serves_until_its_grace_deadline_and_is_withheld_after_it(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any, worker_source_org: Any
) -> None:
    """Fails when one retirement pass with source syncing off leaves a due source without
    the deadline now plus the grace period, when a second pass moves it, when a source
    is withheld before its deadline or serves after it, when its card or worklist entry
    does not say so with the deadline, when a reader is not told by its name alone, or
    when a restart past the deadline serves it again."""
    set_query_tag("test.ack_grace")
    org = worker_source_org(unique_org("ack-grace"))
    _upgraded(monkeypatch, org)
    grace = timedelta(days=int(settings.knowledge_collection_wide_ack_grace_days))
    async with _in_process.served(monkeypatch) as http:
        w = _World(http, org, mint_test_token)
        await _native(org)
        await _assigned(org)
        before = datetime.now(UTC)
        await source_retirements.run_once()
        after = datetime.now(UTC)
        due = {name: (await _stored(org, name)).ack_due_at for name in (LEDGER, NOTES)}
        for name, at in due.items():
            assert before + grace <= _at(at) <= after + grace, (name, at)
        await source_retirements.run_once()
        assert {name: (await _stored(org, name)).ack_due_at for name in due} == due

        answer = await w.searched()
        assert [hit["source_uri"] for hit in answer["results"]] == [DOC]
        assert not _named(answer)
        rule = await w.rule(LEDGER)
        assert rule["acknowledgement"] == "ack_due"
        assert _answered(rule["acknowledgement_due_at"]) == _at(due[LEDGER])
        notes = await w.rule(NOTES)
        assert (notes["acknowledgement"], notes.get("upstream_rights")) == ("declaration_due", None)
        assert await w.due("acknowledgement_due") == [(LEDGER, "ack_due")]
        assert await w.due("declaration_due") == [(NOTES, "declaration_due")]

        _clock_past(monkeypatch, *due.values())
        answer = await w.searched()
        assert answer["results"] == []
        assert _named(answer) == {(NS, LEDGER), (NS, NOTES)}
        assert answer["coverage"]["complete"] is False
        block = json.dumps(answer["coverage"])
        assert DOC not in block and WORD not in block, block
        assert (await w.rule(LEDGER))["acknowledgement"] == "withheld"
        assert await w.due("acknowledgement_due") == [(LEDGER, "withheld")]
        assert await w.due("declaration_due") == [(NOTES, "withheld")]

    # A restart keeps no answer: the deadline the rows hold still withholds.
    copy_freshness.reset()
    async with _in_process.served(monkeypatch) as http:
        w = _World(http, org, mint_test_token)
        answer = await w.searched()
        assert answer["results"] == [] and _named(answer) == {(NS, LEDGER), (NS, NOTES)}
        rule = await w.rule(LEDGER)
        assert rule["acknowledgement"] == "withheld"
        assert _answered(rule["acknowledgement_due_at"]) == _at(due[LEDGER])
        await source_retirements.run_once()
        assert (await _stored(org, LEDGER)).ack_due_at == due[LEDGER]


async def test_two_replicas_passes_store_one_deadline(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any, worker_source_org: Any
) -> None:
    """Fails when two replicas' stamp passes run together stamp a source twice or fail,
    or when a replica answers a deadline other than the one the row holds."""
    set_query_tag("test.ack_grace")
    org = worker_source_org(unique_org("ack-grace-replicas"))
    _upgraded(monkeypatch, org)
    async with _in_process.served(monkeypatch) as http:
        w = _World(http, org, mint_test_token)
        await _native(org)

        def budget() -> PassBudget:
            start = time.monotonic()
            return PassBudget(start, start + 30.0)

        passes = await asyncio.gather(
            *(
                collection_wide_ack.stamp_due(
                    budget(), worker=source_retirements.WORKER, actor=SYNC_WORKER_ACTOR
                )
                for _ in range(2)
            )
        )
        assert sum(p.stamped for p in passes) == 1 and not any(p.failed for p in passes)
        due = (await _stored(org, LEDGER)).ack_due_at
        for _ in range(2):
            copy_freshness.reset()
            rule = await w.rule(LEDGER)
            assert _answered(rule["acknowledgement_due_at"]) == _at(due)


async def test_a_withheld_source_applies_deletions_and_fetches_nothing_new(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any, worker_source_org: Any
) -> None:
    """Fails when an update that touches neither the source's access nor its declaration
    is refused before or after the deadline; when a native source past its deadline keeps
    the copy of a file deleted upstream, or fetches a file added or changed upstream; or
    when the acknowledgement that ends the withhold does not ask for the full sync that
    takes what changed meanwhile."""
    set_query_tag("test.ack_grace")
    org = worker_source_org(unique_org("ack-grace-sync"))
    _upgraded(monkeypatch, org)
    gone, kept, added = (f"1{uuid.uuid4().hex}" for _ in range(3))
    drive = _Drive(
        {
            gone: ("2026-01-01T00:00:00.000Z", "The slag heap entry of the north pit."),
            kept: ("2026-01-02T00:00:00.000Z", f"The {WORD} ledger, first count."),
        }
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(drive.answer))

    async def token(_account: Any) -> str:
        return "tok"

    monkeypatch.setattr(gdrive, "access_token", token)
    monkeypatch.setattr(gdrive, "get_client", lambda: client)
    try:
        async with _in_process.served(monkeypatch) as http:
            w = _World(http, org, mint_test_token)
            src = await _synced_native(org)
            first = await source_sync.run_sync(org=org, namespace=NS, only=LEDGER, full=True)
            assert (first.changed, first.failed) == (2, 0), first.errors
            await source_retirements.run_once()
            due = (await _stored(org, LEDGER)).ack_due_at
            assert due
            # A schedule change, before the deadline and after it.
            await w.op(w.admin, "knowledge.source.update", name=LEDGER, paused=True)
            assert (await _stored(org, LEDGER)).paused
            _clock_past(monkeypatch, due)
            await w.op(w.admin, "knowledge.source.update", name=LEDGER, paused=False)
            held = await _stored(org, LEDGER)
            assert not held.paused and held.ack_due_at == due
            assert (await w.rule(LEDGER))["acknowledgement"] == "withheld"

            # Deleted, changed and added upstream while withheld.
            drive.files = {
                kept: ("2026-01-05T00:00:00.000Z", f"The {WORD} ledger, second count."),
                added: ("2026-01-06T00:00:00.000Z", f"The {WORD} ledger of the west pit."),
            }
            drive.fetched.clear()
            turn = await source_sync.run_sync(org=org, namespace=NS, only=LEDGER, full=True)
            assert (turn.removed, turn.changed, turn.failed) == (1, 0, 0), turn.errors
            assert drive.fetched == []
            live = await _live(org, gone, kept, added)
            assert list(live) == [kept] and "first count" in live[kept]

            shown = await w.op(w.admin, "knowledge.source.update", name=LEDGER, dry_run=True)
            await w.op(
                w.admin,
                "knowledge.source.update",
                name=LEDGER,
                collection_wide_ack=shown["ack_hash"],
            )
            assert (await w.rule(LEDGER))["acknowledgement"] == "ok"
            detail = await _sync_detail(src)
            assert detail.get("full") is True and detail.get("requested_at"), detail
            after = await source_sync.run_sync(org=org, namespace=NS, only=LEDGER)
            assert (after.changed, after.failed) == (2, 0), after.errors
            assert sorted(drive.fetched) == sorted([kept, added])
            live = await _live(org, gone, kept, added)
            assert sorted(live) == sorted([kept, added]) and "second count" in live[kept]
    finally:
        await client.aclose()


async def test_a_worker_source_due_a_declaration_takes_it_from_a_person_over_http(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any, worker_source_org: Any
) -> None:
    """Fails when a worker source past the deadline of its declaration is declared over
    MCP, where no person declares, when the declaration over HTTP of an admin of its
    collection who did not assign it is refused or leaves it withheld or due, or when its
    card does not show the declaration, who made it and when."""
    set_query_tag("test.ack_grace")
    org = worker_source_org(unique_org("ack-grace-declare"))
    _upgraded(monkeypatch, org)
    async with _in_process.served(monkeypatch) as http:
        w = _World(http, org, mint_test_token)
        await _assigned(org)
        await source_retirements.run_once()
        due = (await _stored(org, NOTES)).ack_due_at
        _clock_past(monkeypatch, due)
        assert (await w.rule(NOTES))["acknowledgement"] == "withheld"
        assert _named(await w.searched()) == {(NS, NOTES)}

        refused = await w.mcp(
            w.admin, "knowledge.source.update", name=NOTES, upstream_rights="none"
        )
        assert refused.get("isError") is True, refused
        held = await _stored(org, NOTES)
        assert (held.upstream_rights, held.ack_due_at) == ({}, due)

        # A declaration is dated with the clock its audit row takes.
        monkeypatch.setattr(collection_wide_ack, "utc_now", utc_now)
        other = w.token(OTHER_ADMIN, "admin", "writer")
        await w.op(other, "knowledge.source.update", name=NOTES, upstream_rights="none")
        held = await _stored(org, NOTES)
        assert held.upstream_rights["value"] == "none" and held.ack_due_at == ""
        rule = await w.rule(NOTES)
        assert (rule.get("acknowledgement"), rule["upstream_rights"]) == (None, "none")
        assert _answered(rule["upstream_rights_at"]) == _at(held.upstream_rights["at"])
        assert await w.declarer(NOTES) == OTHER_ADMIN
        assert not _named(await w.searched())
        assert await w.due("declaration_due") == []
