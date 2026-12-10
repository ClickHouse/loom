"""A document source assigned to a worker subject, against a real ClickHouse and a
running server: the registry row with every column, the op from the first call to
what a reader of the namespace is shown, and the removal that retires its copies."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

WORKER = "sa:fleet:scout"
HOME = "fleet-scout"
HOST = "host-control"
DIGEST = "ab" * 32


def _row(org: str, source_id: str = "11111111-2222-4333-8444-555555555555") -> Any:
    from server.knowledge.domain.assigned_source import (
        AssignedItem,
        AssignedSourceConfig,
        encode_assigned_source,
    )

    return encode_assigned_source(
        org=org,
        namespace=HOME,
        name="notes",
        source_id=source_id,
        worker_subject=WORKER,
        registrant=HOST,
        config=AssignedSourceConfig(
            version=1,
            reader="pages",
            ref="notes-1",
            generation=7,
            profile_digest=DIGEST,
            selection="selected",
            changed_since=True,
            max_documents=40,
            paused=True,
        ),
        items=(AssignedItem(id="page-1"), AssignedItem(id="page/2 ü")),
    )


@pytest.mark.asyncio
async def test_an_assigned_row_reads_back_with_every_column(worker_source_org: Any) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth.self_signup import provision_account
    from server.core.ch import get_client, own_write_reads
    from server.knowledge.domain import sources as domain
    from server.knowledge.domain.assigned_source import decode_assigned_source
    from server.knowledge.store import sources

    ch = get_client()
    org = worker_source_org(unique_org("assigned-source"))
    row = _row(org)
    try:
        await ch.connect()
        await sources.insert_assigned_source(row)
        got = await sources.get_source(org, HOME, "notes")
        assert got is not None
        # Every field the registry stores, as written; the stamps and the row's version
        # are the store's.
        assert got.version > 0
        for field in dataclasses.fields(domain.KnowledgeSource):
            if field.name not in ("created_at", "updated_at", "version"):
                assert getattr(got, field.name) == getattr(row, field.name), field.name
        assert got.created_at is not None and got.updated_at is not None
        assert domain.is_assigned(got)
        assert decode_assigned_source(got) == decode_assigned_source(row)
        assert await sources.list_sources(org, HOME) == [got]
        assert await sources.latest_source(org, HOME, "notes") == got
        assert await sources.holds_assigned(org, HOME)
        assert not await sources.holds_assigned(org, "fleet-other")
        # It has no owner, so it counts against the namespace and against no person.
        assert await sources.active_count(org, HOME) == 1
        assert await sources.active_count(org, HOME, connected=True) == 0

        # A retired row keeps the subject and is no longer held.
        await sources.insert_source(dataclasses.replace(got, active=False))
        gone = await sources.latest_source(org, HOME, "notes")
        assert gone is not None and not gone.active and gone.worker_subject == WORKER
        assert gone.created_at == got.created_at
        assert not await sources.holds_assigned(org, HOME)

        # The agent's home is what its first exchange makes: the directory row its trust
        # tags and the agent's own admin grant. That grant is no share; a share is a
        # live grant the agent made to another subject.
        assert not await sources.is_agent_home(org, HOME, tag="machine:fleet", agent=WORKER)
        await provision_account(
            org=org, namespace=HOME, subject=WORKER, contact_email="", tags=["machine:fleet"]
        )
        assert await sources.is_agent_home(org, HOME, tag="machine:fleet", agent=WORKER)
        assert not await sources.is_agent_home(org, HOME, tag="machine:other", agent=WORKER)
        assert not await sources.is_agent_home(
            org, HOME, tag="machine:fleet", agent="sa:fleet:other"
        )
        with own_write_reads():
            owner = await ch.query_all(
                "SELECT subject, role, granted_by FROM loom.namespace_grants FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String}",
                params={"org": org, "ns": HOME},
            )
        assert [(g["subject"], g["role"], g["granted_by"]) for g in owner] == [
            (WORKER, "admin", WORKER)
        ]
        assert not await sources.lent_by(org, HOME, WORKER)
        await ch.insert(
            "loom.namespace_grants",
            [
                {
                    "org": org,
                    "namespace": HOME,
                    "subject": "sa:fleet:mate",
                    "role": "viewer",
                    "granted_by": WORKER,
                    "version": 1,
                }
            ],
        )
        assert await sources.lent_by(org, HOME, WORKER)
        assert not await sources.lent_by(org, HOME, "sa:some-admin")
    finally:
        await ch.disconnect()


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30
    )


def test_an_administrator_assigns_a_source_and_a_reader_is_shown_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    org = worker_source_org(unique_org("assigned-op"))
    # The agent's home as its first exchange leaves it (`provision_account`): the
    # directory row and the agent's own admin grant.
    ch_client.insert(
        "loom.namespaces",
        [[org, HOME, WORKER, ["machine:fleet"]]],
        column_names=["org", "namespace", "owner_email", "tags"],
    )
    ch_client.insert(
        "loom.namespace_grants",
        [[org, HOME, WORKER, "admin", WORKER, 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    body = {
        "org": org,
        "namespace": HOME,
        "name": "notes",
        "worker_subject": WORKER,
        "reader": "pages",
        "ref": "notes-1",
        "generation": 1,
        "profile_digest": DIGEST,
        "selection": "selected",
        "items": [{"id": "page-1"}, {"id": "page-2"}],
    }
    op = "knowledge.source.worker_assign"

    # The worker subject itself is refused, and a namespace that is not its home.
    worker = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=WORKER)
    refused = _post(control_plane_url, worker, op, body)
    assert refused.status_code == 403, refused.text[:300]
    assert refused.json()["detail"]["code"] == "SOURCE_WORKER_SELF_ASSIGNED"
    elsewhere = mint_test_token(org=org, namespaces=["team-docs"], roles=["admin"], subject=HOST)
    refused = _post(control_plane_url, elsewhere, op, {**body, "namespace": "team-docs"})
    assert refused.status_code == 422, refused.text[:300]
    assert refused.json()["detail"]["code"] == "SOURCE_WORKER_NAMESPACE"
    # A writer of the namespace does not pass the op's role.
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    assert _post(control_plane_url, writer, op, body).status_code == 403

    made = _post(control_plane_url, host, op, body)
    assert made.status_code == 200, made.text[:300]
    first = made.json()
    assert (first["name"], first["created"], first["changed"]) == ("notes", True, True)
    again = _post(control_plane_url, host, op, body).json()
    assert (again["source_id"], again["created"], again["changed"]) == (
        first["source_id"],
        False,
        False,
    )
    changed = _post(control_plane_url, host, op, {**body, "generation": 2, "paused": True}).json()
    assert (changed["source_id"], changed["created"], changed["changed"]) == (
        first["source_id"],
        False,
        True,
    )
    moved = _post(control_plane_url, host, op, {**body, "ref": "notes-2"})
    assert moved.status_code == 409 and moved.json()["detail"]["code"] == "SOURCE_REPLACED"
    other = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="other-admin")
    managed = _post(control_plane_url, other, op, {**body, "generation": 3})
    assert managed.status_code == 403
    assert managed.json()["detail"]["code"] == "SOURCE_MANAGED_BY_REGISTRANT"

    # A reader of the namespace is shown the source; no entry carries a credential.
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME}
    listed = _post(control_plane_url, viewer, "knowledge.source.list", at)
    assert listed.status_code == 200, listed.text[:300]
    inspected = _post(
        control_plane_url, viewer, "knowledge.source.inspect", {**at, "name": "notes"}
    )
    assert inspected.status_code == 200, inspected.text[:300]
    for shown in (listed.json()["sources"][0], inspected.json()):
        assert (shown["kind"], shown["credential_mode"], shown["access"]) == (
            "mcp",
            "worker",
            "namespace",
        )
        assert shown["items"] == [{"id": "page-1"}, {"id": "page-2"}]
        assert (shown["worker_subject"], shown["reader"], shown["managed_by"]) == (
            WORKER,
            "pages",
            HOST,
        )
        rule = shown["access_rule"]
        assert (rule["reader_policy"], rule["stores_copy"], rule["later_matches"]) == (
            "collection_wide",
            True,
            False,
        )

    # The ops made for a native source refuse it and leave it as it is.
    named = {**at, "name": "notes"}
    for native, extra in (
        ("knowledge.source.check", {}),
        ("knowledge.source.update", {"add_items": [{"type": "page", "id": "a" * 32}]}),
    ):
        answer = _post(control_plane_url, host, native, {**named, **extra})
        assert answer.status_code == 422, f"{native}: {answer.text[:300]}"
        assert answer.json()["detail"]["code"] == "SOURCE_WORKER_OWNED", native
    after = _post(control_plane_url, viewer, "knowledge.source.inspect", named).json()
    assert after["items"] == [{"id": "page-1"}, {"id": "page-2"}]


def test_a_namespace_claimed_at_sign_up_is_refused_as_a_persons_own_place(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the mark an agent's claim leaves, which starts as a trust's tag does
    and names no trust, makes the namespace read as an agent's own: the refusal would
    send the administrator to an agent's subject, and no agent's subject is accepted
    there."""
    from server.auth.claim_codes import CLAIMED_TAG

    org = worker_source_org(unique_org("assigned-claimed"))
    claimed = "agent-quill"
    # An agent's home as its trust leaves it, and a namespace as agent sign-up and its
    # claim leave it: its own owner, carrying the claim's mark.
    ch_client.insert(
        "loom.namespaces",
        [[org, HOME, WORKER, ["machine:fleet"]], [org, claimed, claimed, [CLAIMED_TAG]]],
        column_names=["org", "namespace", "owner_email", "tags"],
    )
    host = mint_test_token(org=org, namespaces=[HOME, claimed], roles=["admin"], subject=HOST)
    body = {
        "org": org,
        "name": "guide",
        "worker_subject": "sa:docs-sync",
        "reader": "pages",
        "ref": "docs-1",
        "generation": 1,
        "profile_digest": DIGEST,
        "selection": "listed",
        "items": [{"id": "space-1"}],
    }
    for namespace, code in ((HOME, "SOURCE_WORKER_NAMESPACE"), (claimed, "PERSONAL_NAMESPACE")):
        refused = _post(
            control_plane_url,
            host,
            "knowledge.source.worker_assign",
            {**body, "namespace": namespace},
        )
        assert refused.status_code == 422, refused.text[:300]
        assert refused.json()["detail"]["code"] == code, namespace


def _agent_home(ch_client: Any, org: str) -> None:
    """The agent's home as its first exchange leaves it: the directory row and the
    agent's own admin grant."""
    ch_client.insert(
        "loom.namespaces",
        [[org, HOME, WORKER, ["machine:fleet"]]],
        column_names=["org", "namespace", "owner_email", "tags"],
    )
    ch_client.insert(
        "loom.namespace_grants",
        [[org, HOME, WORKER, "admin", WORKER, 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )


def _assignment(org: str) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": HOME,
        "name": "notes",
        "worker_subject": WORKER,
        "reader": "pages",
        "ref": "notes-1",
        "generation": 1,
        "profile_digest": DIGEST,
        "selection": "selected",
        "items": [{"id": "page-0"}, {"id": "page-1"}, {"id": "page-2"}],
    }


def _aged(entry: Any) -> Any:
    """`entry` as queued long enough ago that no upload sent before it can still land."""
    from server.knowledge.app import source_retirements as cleanup
    from server.settings import settings

    bound = settings.knowledge_source_sync_max_pass_seconds + cleanup.CLEAR_MARGIN_SECONDS
    queued = datetime.now(UTC) - timedelta(seconds=bound + 60)
    return dataclasses.replace(entry, queued_at=queued.replace(microsecond=0).isoformat())


@contextlib.contextmanager
def _scan_from(entry: Any) -> Any:
    """A pass of the retirement worker over `entry` alone. The queue is shared with every
    other test's entries: a pass that took another test's entry would hold that source's
    turn lease, and the pass of that test would skip its own entry as busy."""
    from unittest import mock

    from server.knowledge.app import source_retirements as cleanup
    from server.workers import pass_context

    page = cleanup.queue.page

    async def own(after: Any) -> list[dict[str, Any]]:
        return [row for row in await page(after) if row["state_key"] == entry.key]

    with (
        pass_context.ensure_pass(cleanup.WORKER) as ctx,
        mock.patch.object(cleanup.queue, "page", own),
    ):
        ctx.resume_cursor = json.dumps([entry.key, ""])
        yield


@pytest.mark.asyncio
async def test_removal_leaves_no_live_copy_and_no_hit(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    from server.core import pg
    from server.core.ch import get_client
    from server.core.pg_lease import PublicationPending
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app import source_retirements as cleanup
    from server.knowledge.app import writes
    from server.knowledge.domain.assigned_source import assigned_uri
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import source_retirements as queue
    from server.memory.domain.provenance import pipeline_actor

    org = worker_source_org(unique_org("assigned-removal"))
    _agent_home(ch_client, org)
    at = {"org": org, "namespace": HOME}
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    reader = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    op = "knowledge.source.worker_assign"
    made = _post(control_plane_url, host, op, _assignment(org))
    assert made.status_code == 200, made.text[:300]
    source_id = made.json()["source_id"]
    copies = [assigned_uri(source_id, f"page-{n}") for n in range(3)]
    members_own = assigned_uri(source_id, "members-own")

    def hits() -> set[str]:
        query = {**at, "query": "zeppelin mooring checklist", "top_k": 10}
        found = _post(control_plane_url, reader, "knowledge.search", query)
        assert found.status_code == 200, found.text[:300]
        return {hit["source_uri"] for hit in found.json()["results"]}

    def held(uri: str) -> bool:
        got = _post(control_plane_url, reader, "knowledge.get", {**at, "source_uri": uri})
        assert got.status_code == 200, got.text[:300]
        return bool(got.json()["found"])

    ch = get_client()
    try:
        await ch.connect()
        # Three copies as a sync turn writes them, and a member's own document at an
        # address of the same form.
        with pipeline_actor(SYNC_WORKER_ACTOR):
            for n, uri in enumerate(copies):
                text = f"Zeppelin mooring checklist, part {n}. " + "Check the mast. " * 6
                with contextlib.suppress(PublicationPending):
                    await writes.handle_knowledge_upsert(
                        KnowledgeUpsertInput(
                            org=org,
                            namespace=HOME,
                            source_uri=uri,
                            content=text,
                            title=f"Mooring {n}",
                            tags=["source:notes"],
                            source_class="imported",
                        )
                    )
        mine = {"source_uri": members_own, "content": "A zeppelin mooring checklist of my own."}
        added = _post(control_plane_url, writer, "knowledge.add", {**at, **mine})
        assert added.status_code == 200, added.text[:300]
        assert set(copies) <= hits() and all(held(uri) for uri in copies)

        # A namespace administrator who did not assign the source is refused.
        remove = {**at, "name": "notes", "confirm": "notes"}
        other = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="other")
        refused = _post(control_plane_url, other, "knowledge.source.remove", remove)
        assert refused.status_code == 403, refused.text[:300]
        assert refused.json()["detail"]["code"] == "SOURCE_MANAGED_BY_REGISTRANT"
        assert set(copies) <= hits()

        removed = _post(control_plane_url, host, "knowledge.source.remove", remove)
        assert removed.status_code == 200, removed.text[:300]
        assert removed.json() == {"name": "notes", "documents_pending": 0, "copies": "retiring"}
        # No read answers a copy once the call returned; the member's document stays.
        assert not set(copies) & hits() and not any(held(uri) for uri in copies)
        assert held(members_own) and members_own in hits()
        listed = _post(control_plane_url, reader, "knowledge.source.list", at)
        assert listed.json()["sources"] == []

        # The name is taken while the entry waits for an upload still in flight.
        entry = queue.Retirement(org, HOME, "notes", source_id, "mcp", HOME)
        again = _post(control_plane_url, host, op, _assignment(org))
        assert again.status_code == 409, again.text[:300]
        assert again.json()["detail"]["code"] == "SOURCE_RETIRING"
        with _scan_from(entry):
            await cleanup.run_once()
        assert await queue.pending(entry)
        # Past its age the worker clears it, and the name takes a new registration.
        await queue.write(_aged(entry), pending=True)
        with _scan_from(entry):
            await cleanup.run_once()
        assert not await queue.pending(entry)
        again = _post(control_plane_url, host, op, _assignment(org))
        assert again.status_code == 200, again.text[:300]
        assert again.json()["created"] is True and again.json()["source_id"] != source_id
        assert not any(held(uri) for uri in copies) and held(members_own)
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


@pytest.mark.asyncio
async def test_the_queue_scan_reads_a_namespace_home_entry() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core import pg
    from server.core.ch import get_client
    from server.core.naming import new_mirror_name
    from server.knowledge.store import source_retirements as queue

    ch = get_client()
    org, source_id = unique_org("assigned-queue"), str(uuid.uuid4())
    queued_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    assigned = queue.Retirement(org, HOME, "notes", source_id, "mcp", HOME, queued_at=queued_at)
    mirrored = queue.Retirement(org, "team", "decks", source_id, "gdrive", new_mirror_name())
    try:
        await ch.connect()
        for item in (assigned, mirrored):
            await queue.write(item, pending=True)
        # One id under two homes of one org: the scan answers both, each from its row.
        found = [
            queue.from_row(row)
            for row in await queue.page((assigned.key[:-1], ""))
            if row["org"] == org
        ]
        assert sorted(found, key=lambda item: item.home) == sorted(
            (assigned, mirrored), key=lambda item: item.home
        )
        assert await queue.pending(assigned) and await queue.pending(mirrored)
        await queue.write(assigned, pending=False)
        assert not await queue.pending(assigned) and await queue.pending(mirrored)
        left = [row for row in await queue.page((assigned.key[:-1], "")) if row["org"] == org]
        assert [queue.from_row(row) for row in left] == [mirrored]
        await queue.write(mirrored, pending=False)
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


@pytest.mark.recovery
@pytest.mark.asyncio
async def test_two_passes_retire_each_copy_once(worker_source_org: Any) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.core import leases, pg
    from server.core.ch import get_client, own_write_reads
    from server.knowledge.api.models_sources import KnowledgeSourceRemoveInput
    from server.knowledge.app import sources as source_ops
    from server.knowledge.domain.assigned_source import assigned_uri
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, turn_lease_name
    from server.knowledge.store import source_retirements as queue
    from server.knowledge.store import sources
    from server.knowledge.workers import source_retirements as worker
    from server.operations.base import Role

    ch = get_client()
    org = worker_source_org(unique_org("assigned-passes"))
    # An id that sorts at the head of the queue, which other tests' entries share.
    source_id = "00000000-0000-4000-8000-" + uuid.uuid4().hex[:12]
    copies = [assigned_uri(source_id, f"page-{n}") for n in range(200)]
    host = AuthInfo(
        subject=HOST, org=org, namespaces=(HOME,), roles=(Role.ADMIN,), is_service_account=True
    )
    try:
        await ch.connect()
        await sources.insert_assigned_source(_row(org, source_id))
        await ch.insert(
            "loom.documents",
            [
                {
                    "org": org,
                    "namespace": HOME,
                    "source_uri": uri,
                    "content": "A copy.",
                    "actor": SYNC_WORKER_ACTOR,
                    "tags": ["source:notes"],
                }
                for uri in copies
            ],
        )
        # A sync turn holds the source while it is removed, so the call retires nothing.
        token = current_auth_var.set(host)
        try:
            async with leases.cluster_lease(turn_lease_name(org, HOME, "notes"), ttl_s=120.0):
                out = await source_ops.handle_knowledge_source_remove(
                    KnowledgeSourceRemoveInput(
                        org=org, namespace=HOME, name="notes", confirm="notes"
                    )
                )
        finally:
            current_auth_var.reset(token)
        assert out.documents_pending == 200
        entry = queue.Retirement(org, HOME, "notes", source_id, "mcp", HOME)
        await queue.write(_aged(entry), pending=True)

        with _scan_from(entry):
            await asyncio.gather(worker.run_pass(), worker.run_pass())
        with own_write_reads():
            assert await sources.count_assigned_copies(org, HOME, source_id) == 0
            assert not await queue.pending(entry)
            # One audit row a page, and the pages together name each copy once.
            audited = await ch.query_one(
                "SELECT sum(JSONExtractUInt(subject, 'documents')) AS n FROM loom.audit_log "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND event_type = 'knowledge.delete' "
                "AND JSONExtractString(subject, 'source_id') = {id:String}",
                {"org": org, "ns": HOME, "id": source_id},
            )
            tombstones = await ch.query_one(
                "SELECT count() AS n, uniqExact(source_uri) AS uris FROM loom.documents "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND superseded_at IS NOT NULL",
                {"org": org, "ns": HOME},
            )
        assert audited is not None and int(audited["n"]) == 200
        assert tombstones is not None
        assert (int(tombstones["n"]), int(tombstones["uris"])) == (200, 200)
        gone = await sources.latest_source(org, HOME, "notes")
        assert gone is not None and not gone.active and not gone.pending_delete
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


@pytest.mark.recovery
def test_an_erasure_during_a_turn_ends_it_and_leaves_no_row(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a turn goes on uploading into a namespace whose erasure has started
    (its next op is not answered CLAIM_LOST), or the erasure's census finds a row of
    the namespace left."""
    import hashlib
    import time
    from concurrent.futures import ThreadPoolExecutor

    org = worker_source_org(unique_org("assigned-erasure"))
    _agent_home(ch_client, org)
    at = {"org": org, "namespace": HOME}
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    worker = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    made = _post(control_plane_url, host, "knowledge.source.worker_assign", _assignment(org))
    assert made.status_code == 200, made.text[:300]
    poll = {"org": org, "readers": ["pages"], "profile_digests": [DIGEST]}
    turn = _post(control_plane_url, worker, "knowledge.source.worker.claim", poll).json()
    assert turn["status"] == "claimed", turn

    def put(n: int) -> httpx.Response:
        text = f"Mooring log, entry {n}: the mast held through the squall."
        upload = {
            "document_id": f"page-{n}",
            "revision": "r1",
            "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "title": f"Entry {n}",
            "mime_type": "text/plain",
            "payload": text,
        }
        return _post(
            control_plane_url,
            worker,
            "knowledge.source.worker.put",
            {**at, "name": "notes", "claim": turn["claim"], **upload},
        )

    first = put(0)
    assert first.status_code == 200 and first.json()["status"] == "stored", first.text[:300]

    def erase() -> httpx.Response:
        return httpx.post(
            f"{control_plane_url}/v1/erasure.request",
            json={
                "org": org,
                "scope_type": "namespace",
                "scope_value": HOME,
                "requester": "ops@example.com",
            },
            headers={"Authorization": f"Bearer {admin}"},
            timeout=180,
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        erasing = pool.submit(erase)
        # The turn uploads on while the erasure starts. Its first step retires the
        # source, and from then every op of the turn is refused; the refusal gives the
        # turn's lease up, which that step waits for.
        answers = []
        while not erasing.done() and (not answers or answers[-1].status_code == 200):
            answers.append(put(len(answers) + 1))
            time.sleep(0.5)  # inside the upload bucket's burst for the saga's whole run
        erased = erasing.result(timeout=180)
    lost = answers[-1] if answers[-1].status_code != 200 else put(999)
    assert lost.status_code == 409 and lost.json()["detail"]["code"] == "CLAIM_LOST", lost.text
    assert all(a.json()["status"] == "stored" for a in answers if a.status_code == 200)
    assert erased.status_code == 200, erased.text[:300]
    receipt = erased.json()
    assert receipt["status"] == "completed", receipt
    assert (receipt["residue"], receipt["residue_count"]) == ({}, 0) and receipt["verified_at"]
    assert receipt["census"] and set(receipt["census"].values()) == {0}
    # No live document or chunk of the namespace is left, uploaded before the erasure or
    # while it started.
    from server.knowledge.domain.live_chunks import live_chunk_sql

    for table, live in (
        ("loom.documents FINAL", "superseded_at IS NULL"),
        ("loom.chunks", live_chunk_sql(namespace="ns")),
    ):
        left = ch_client.query(
            f"SELECT count() FROM {table} WHERE org = {{org:String}} "
            f"AND namespace = {{ns:String}} AND {live}",
            parameters={"org": org, "ns": HOME},
        ).result_rows[0][0]
        assert left == 0, table
    assert put(1000).status_code == 409
